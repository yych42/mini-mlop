import _thread
import atexit
import logging
import multiprocessing
import os
import queue
import signal
import threading
import time
import traceback
from typing import Any, Dict, Mapping, Union

import mini_mlop as mlop

from .api import (
    make_compat_alert_v1,
    make_compat_monitor_v1,
    make_compat_start_v1,
    make_compat_trigger_v1,
    make_compat_webhook_v1,
)
from .auth import login
from .data import Data
from .file import Artifact, Audio, File, Image, Text, Video
from .iface import ServerInterface
from .log import console, setup_logger, teardown_logger, uncaptured
from .store import DataStore
from .sys import System
from .util import dict_to_json, get_char, get_val, to_json

logger = logging.getLogger(f"{__name__.split('.')[0]}")
tag = "Operation"


class OpMonitor:
    def __init__(self, op) -> None:
        self.op = op
        self._stop_event = threading.Event()
        self._thread = None
        self._thread_monitor = None

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(
                target=self.op._worker, args=(self._stop_event.is_set,), daemon=True
            )
            self._thread.start()
        if self._thread_monitor is None:
            self._thread_monitor = threading.Thread(
                target=self._worker_monitor,
                args=(self._stop_event.is_set,),
                daemon=True,
            )
            self._thread_monitor.start()

    def stop(self, code: Union[int, None] = None) -> None:
        self._stop_event.set()
        for t in [self._thread, self._thread_monitor]:
            if t is not None:
                t.join()  # timeout=self.op.settings.x_sys_sampling_interval
                t = None
        if isinstance(code, int):
            self.op.settings._op_status = code
        elif self.op.settings._op_status == -1:
            self.op.settings._op_status = 0

    def _cancel(self):
        """The run was stopped from the server. Interrupt the main thread so
        the script unwinds like a CTRL+C and buffered data still gets sent;
        if it has not exited by the next few checks, exit hard."""
        self._cancelled = getattr(self, "_cancelled", 0) + 1
        if self._cancelled == 1:
            logger.critical(f"{tag}: run was stopped from the server; interrupting")
            self.op.settings._op_status = signal.SIGINT.value
            _thread.interrupt_main()
        elif self._cancelled > 8:
            logger.critical(f"{tag}: run did not stop; exiting")
            os._exit(signal.SIGINT.value)

    @uncaptured
    def _worker_monitor(self, stop):
        while not stop():
            try:
                self.op._iface.publish(
                    num=make_compat_monitor_v1(self.op.settings._sys.monitor()),
                    timestamp=time.time(),
                    step=self.op._step,
                ) if self.op._iface else None
                r = (
                    self.op._iface._post_v1(
                        self.op.settings.url_trigger,
                        self.op._iface.headers,
                        make_compat_trigger_v1(self.op.settings),
                        client=self.op._iface.client,
                    )
                    if self.op._iface
                    else None
                )
                if hasattr(r, "json") and r.json()["status"] == "CANCELLED":
                    self._cancel()
            except Exception as e:
                logger.critical("%s: failed: %s", tag, e)
            time.sleep(self.op.settings.x_sys_sampling_interval)


class Op:
    def __init__(self, config, settings) -> None:
        self.config = config
        self.settings = settings
        self._monitor = OpMonitor(op=self)

        self._step = 0
        if self.settings.mode == "noop":
            self.settings.disable_iface = True
            self.settings.disable_store = True
            self.settings._op_id = self.settings._request_id
            if self.settings._resume_step is not None:
                self._step = self.settings._resume_step
        else:
            # TODO: set up tmp dir
            login(settings=self.settings)
            if self.settings._sys == {}:
                self.settings._sys = System(self.settings)
            tmp_iface = ServerInterface(config=config, settings=settings)
            try:
                r = tmp_iface._post_v1(
                    self.settings.url_start,  # create-run
                    tmp_iface.headers,
                    make_compat_start_v1(
                        self.config, self.settings, self.settings._sys.get_info()
                    ),
                    client=tmp_iface.client_api,
                )
            finally:
                tmp_iface.client.close()
                tmp_iface.client_storage.close()
                tmp_iface.client_api.close()
            if r is None:
                why = getattr(tmp_iface, "last_rejection", None)
                action = "resume" if self.settings._resume == "must" else "create"
                raise RuntimeError(
                    f"could not {action} a run on {self.settings.url_base()}"
                    + (f": {why}" if why else "; see the log lines above for the server's response")
                )
            data = r.json()
            self.settings.url_view = data["url"]
            self.settings._op_id = data["runId"]
            if data.get("projectName"):
                self.settings.project = data["projectName"]
            if data.get("runName"):
                self.settings._op_name = data["runName"]
            self.settings._resumed = bool(data.get("resumed", False))
            if data.get("clientId") is not None:
                self.settings._client_id = data["clientId"]
            if self.settings._resumed and data.get("config") is not None:
                self.config = data["config"]
            if self.settings._resumed:
                if self.settings._resume_step is not None:
                    self._step = self.settings._resume_step
                elif data.get("lastStep") is not None:
                    self._step = int(data["lastStep"])
            verb = "resumed" if self.settings._resumed else "started"
            logger.info(f"{tag}: {verb} run {str(self.settings._op_id)}")

            os.makedirs(f"{self.settings.get_dir()}/files", exist_ok=True)
            setup_logger(
                settings=self.settings,
                logger=logger,
                console=console,
            )  # global logger
            to_json(
                [self.settings._sys.get_info()], f"{self.settings.get_dir()}/sys.json"
            )

        self._store = (
            DataStore(config=self.config, settings=settings)
            if not settings.disable_store
            else None
        )
        if (
            self._store
            and self.settings._resumed
            and self.settings._resume_step is not None
        ):
            self._store.rewind(self.settings._resume_step)
        self._iface = (
            ServerInterface(config=self.config, settings=settings)
            if not settings.disable_iface
            else None
        )
        self._queue = queue.Queue()
        self._drained = threading.Event()
        self._drained.set()
        atexit.register(self.finish)

    @property
    def id(self):
        return self.settings._op_id

    @property
    def resumed(self) -> bool:
        return bool(self.settings._resumed)

    def start(self) -> None:
        self._iface.start() if self._iface else None
        self._iface._update_meta(
            list(make_compat_monitor_v1(self.settings._sys.monitor()).keys())
        ) if self._iface else None
        self._monitor.start()
        logger.debug(f"{tag}: started")

        # set globals
        if mlop.ops is None:
            mlop.ops = []
        mlop.ops.append(self)
        mlop.log, mlop.alert, mlop.watch = self.log, self.alert, self.watch

    def log(
        self,
        data: Dict[str, Any],
        step: Union[int, None] = None,
        commit: Union[bool, None] = None,
    ) -> None:
        """Log run data"""
        if self.settings.mode == "perf":
            self._drained.clear()
            self._queue.put((data, step), block=False)
        else:  # bypass queue
            self._log(data=data, step=step)

    def finish(self, code: Union[int, None] = None) -> None:
        """Finish logging"""
        if getattr(self, "_finished", False):
            return
        self._finished = True
        atexit.unregister(self.finish)
        try:
            self._monitor.stop(code)
            self._drained.wait()
            self._store.stop() if self._store else None
            self._iface.stop() if self._iface else None  # fixed order
        except (Exception, KeyboardInterrupt) as e:
            self.settings._op_status = signal.SIGINT.value
            self._iface._update_status(
                self.settings,
                trace={
                    "type": e.__class__.__name__,
                    "message": str(e),
                    "frames": [
                        {
                            "filename": frame.filename,
                            "lineno": frame.lineno,
                            "name": frame.name,
                            "line": frame.line,
                        }
                        for frame in traceback.extract_tb(e.__traceback__)
                    ],
                    "trace": traceback.format_exc(),
                },
            ) if self._iface else None
            logger.critical("%s: interrupted %s", tag, e)
        logger.debug(f"{tag}: finished")
        teardown_logger(logger, console=console)

        self.settings.meta = []
        mlop.ops = [
            op for op in mlop.ops if op.settings._op_id != self.settings._op_id
        ]  # TODO: make more efficient

    def watch(self, module, **kwargs):
        from .compat.torch import _watch_torch

        if any(
            b.__module__.startswith(
                (
                    "torch.nn",
                    "lightning.pytorch",
                    "pytorch_lightning.core.module",
                    "transformers.models",
                )
            )
            for b in module.__class__.__bases__
        ):
            return _watch_torch(module, op=self, **kwargs)
        else:
            logger.error(f"{tag}: unsupported module type {module.__class__.__name__}")
            return None

    def alert(
        self,
        message=None,
        title=__name__.split(".")[0],
        level="INFO",
        wait=0,
        url=None,
        remote=True,
        **kwargs,
    ):
        # TODO: remove legacy compat
        message = kwargs.get("text", message)
        wait = kwargs.get("wait_duration", wait)
        kwargs["email"] = kwargs.get("email", True)

        url = url or self.settings.url_webhook or None

        t = time.time()
        time.sleep(wait)
        if logging._nameToLevel.get(level) is not None:
            logger.log(logging._nameToLevel[level], f"{tag}: {title}: {message}")
        if remote or not url:  # force remote alert
            self._iface._post_v1(
                self.settings.url_alert,
                self._iface.headers,
                make_compat_alert_v1(
                    self.settings, t, message, title, level, url, **kwargs
                ),
                client=self._iface.client,
            ) if self._iface else None
        else:
            self._iface._post_v1(
                url,
                {"Content-Type": "application/json"},
                make_compat_webhook_v1(
                    t, level, title, message, self._step, self.settings.url_view
                ),
                self._iface.client,  # TODO: check client
            ) if self._iface else logger.warning(
                f"{tag}: alert not sent since interface is disabled"
            )

    @uncaptured
    def _worker(self, stop) -> None:
        while not stop() or not self._queue.empty():
            try:
                self._log(
                    *self._queue.get(
                        block=True, timeout=self.settings.x_internal_check_process
                    )
                )
                if self._queue.empty():
                    self._drained.set()
            except queue.Empty:
                self._drained.set()
                continue
            except Exception as e:
                logger.critical("%s: failed: %s", tag, e)
                if self._queue.empty():  # never leave finish() waiting
                    self._drained.set()
                time.sleep(self.settings.x_internal_check_process)  # debounce

    def _log(self, data, step: Union[int, None], t: Union[float, None] = None) -> None:
        if not isinstance(data, Mapping):
            e = ValueError(
                f"unsupported type for logged data: {type(data).__name__}, expected dict"
            )
            logger.critical("%s: failed: %s", tag, e)
            raise e
        if any(not isinstance(k, str) for k in data.keys()):
            e = ValueError("unsupported type for key in dict of logged data")
            logger.critical("%s: failed: %s", tag, e)
            raise e

        self._step = self._step + 1 if step is None else step
        t = time.time() if t is None else t

        # data = data.copy()  # TODO: check mutability
        n, d, f, nm, fm = {}, {}, {}, [], {}
        for k, v in data.items():
            k = get_char(k)  # TODO: remove validation

            if isinstance(v, list):
                nm, fm = self._m(nm, fm, k, v[0])
                for e in v:
                    n, d, f = self._op(n, d, f, k, e)
            else:
                nm, fm = self._m(nm, fm, k, v)
                n, d, f = self._op(n, d, f, k, v)

        # d = dict_to_json(d)  # TODO: add serialisation
        self._store.insert(
            num=n, data=d, file=f, timestamp=t, step=self._step
        ) if self._store else None
        self._iface.publish(
            num=n, data=d, file=f, timestamp=t, step=self._step
        ) if self._iface else None
        self._iface._update_meta(num=nm, df=fm) if (nm or fm) and self._iface else None

    def _m(self, nm, fm, k, v) -> None:
        if k not in self.settings.meta:
            if isinstance(v, File) or isinstance(v, Data):
                if v.__class__.__name__ not in fm:
                    fm[v.__class__.__name__] = []
                fm[v.__class__.__name__].append(k)
            elif isinstance(v, (int, float)) or v.__class__.__name__ == "Tensor":
                nm.append(k)
            self.settings.meta.append(k)
            # d[f"{self.settings.x_meta_label}{k}"] = 0
            logger.debug(f"{tag}: added {k} at step {self._step}")
        return nm, fm

    def _op(self, n, d, f, k, v) -> None:
        if isinstance(v, File):
            if (
                isinstance(v, Artifact)
                or isinstance(v, Text)
                or isinstance(v, Image)
                or isinstance(v, Audio)
                or isinstance(v, Video)
            ):
                v.load(self.settings.get_dir())
            # TODO: add step to serialise data for files
            v._mkcopy(self.settings.get_dir())  # key independent
            # d[k] = int(v._id, 16)
            if k not in f:
                f[k] = []
            f[k].append(v)
        elif isinstance(v, Data):
            if k not in d:
                d[k] = []
            d[k].append(v)
        else:
            n[k] = get_val(v)
        return n, d, f

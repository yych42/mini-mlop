import logging
from typing import Any, Dict, Union

import mini_mlop as mlop

from .op import Op
from .sets import Settings, setup
from .util import gen_id, get_char

logger = logging.getLogger(f"{__name__.split('.')[0]}")
tag = "Init"


class OpInit:
    def __init__(self, config) -> None:
        self.kwargs = None
        self.config: Dict[str, Any] = config

    def init(self) -> Op:
        op = Op(config=self.config, settings=self.settings)
        op.settings.meta = []  # TODO: check
        op.start()
        return op

    def setup(self, settings) -> None:
        self.settings = settings


def _normalize_resume(resume: Union[bool, str, None]) -> Union[str, None]:
    if resume is None or resume is False:
        return None
    if resume is True:
        return "allow"
    if isinstance(resume, str) and resume in ("allow", "must", "never"):
        return resume
    raise ValueError(
        f"invalid resume mode {resume!r}: expected None, False, True, "
        "'allow', 'must', or 'never'"
    )


def init(
    dir: Union[str, None] = None,
    project: Union[str, None] = None,
    name: Union[str, None] = None,
    config: Union[dict, str, None] = None,
    settings: Union[Settings, Dict[str, Any], None] = None,
    id: Union[int, str, None] = None,
    resume: Union[bool, str, None] = None,
    resume_step: Union[int, None] = None,
    **kwargs,
) -> Op:
    # TODO: remove legacy compat
    dir = kwargs.get("save_dir", dir)

    resume_mode = _normalize_resume(resume)
    if id is not None:
        if isinstance(id, bool) or not isinstance(id, (int, str)):
            raise ValueError("id must be a positive integer or non-empty string")
        if isinstance(id, int) and id <= 0:
            raise ValueError("id must be a positive integer or non-empty string")
        if isinstance(id, str) and not id.strip():
            raise ValueError("id must be a positive integer or non-empty string")
    if resume_mode == "must" and id is None:
        raise ValueError("resume='must' requires a run id")
    if resume_step is not None:
        if (
            isinstance(resume_step, bool)
            or not isinstance(resume_step, int)
            or resume_step < 0
        ):
            raise ValueError("resume_step must be a non-negative integer")
        if resume_mode not in ("allow", "must"):
            raise ValueError("resume_step requires resume='allow' or resume='must'")
        if id is None:
            raise ValueError("resume_step requires a run id")

    settings_has_project = (
        isinstance(settings, dict) and bool(settings.get("project"))
    ) or (isinstance(settings, Settings) and settings.project != settings.tag)
    project_explicit = bool(project) or settings_has_project

    settings = setup(settings)
    settings.dir = dir if dir else settings.dir
    settings.project = get_char(project) if project else settings.project
    settings._op_name = (
        get_char(name) if name else gen_id(seed=settings.project)
    )  # datetime.now().strftime("%Y%m%d"), str(int(time.time()))
    settings._op_status = -1
    settings._op_id = None
    settings._request_id = id
    settings._client_id = None
    settings._resume = resume_mode
    settings._resume_step = resume_step
    settings._project_explicit = project_explicit
    settings._resumed = False

    try:
        op = OpInit(config=config)
        op.setup(settings=settings)
        op = op.init()
        return op
    except Exception as e:
        logger.critical("%s: failed, %s", tag, e)  # add early logger
        raise e


def finish(op: Union[Op, None] = None) -> None:
    if op:
        op.finish()
    else:
        for op in mlop.ops:
            op.finish()

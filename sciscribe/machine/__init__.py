"""Machine capability module (HW-010): what a plotter can do, kept out of layout/, web/ and cli.py.

* :mod:`.capabilities` - dataclasses ``Homing``, ``ZFloatWindow``, ``BedFiducials``, ``DryFrame`` and the
  aggregate ``MachineCapabilities``; sources in precedence order: optional sidecar
  ``machine_capabilities.json`` > optional ``capabilities`` section of a profile entry > conservative
  defaults derived from the existing profile fields.  JSON Schema:
  ``sciscribe/data/machine_capabilities.schema.json``.
* :mod:`.dry_frame` - ``dry_frame_program()``: a pen-up / hovering trace of the job's bounding box
  ("3 秒悬空走框") so the operator sees where the job will land.  It never lowers the pen, never homes and
  refuses (never clamps) when the frame leaves the soft limits.
* :mod:`.commands` - the ``dry-frame`` and ``capabilities`` sub-commands (``register(sub)``).

Nothing here talks to a serial port.
"""
from .capabilities import (  # noqa: F401
    SCHEMA_VERSION,
    SIDECAR_NAME,
    BedFiducials,
    CapabilityError,
    DryFrame,
    Fiducial,
    Homing,
    MachineCapabilities,
    ResolvedCapabilities,
    ZFloatWindow,
    find_sidecar,
    resolve_capabilities,
)
from .dry_frame import DryFrameError, dry_frame_program  # noqa: F401

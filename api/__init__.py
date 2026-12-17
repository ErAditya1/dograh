# Ensure SpeechBoundaryFrame compatibility across pipecat versions
try:
    from pipecat.frames.frames import SpeechBoundaryFrame
except (ImportError, AttributeError):
    try:
        from dataclasses import dataclass
        import pipecat.frames.frames
        from pipecat.frames.frames import ControlFrame

        @dataclass
        class SpeechBoundaryFrame(ControlFrame):
            speech_id: str
            beginning: bool

        pipecat.frames.frames.SpeechBoundaryFrame = SpeechBoundaryFrame
    except Exception:
        pass
"""Allow an installed Enterprise wheel to contribute the api.ee subpackage."""

from pkgutil import extend_path

# Keep the checkout (or mounted edition) first, then search installed packages.
__path__ = extend_path(__path__, __name__)


import os as _os
import tempfile as _tempfile

# Keep test runs out of ~/.local/state.
_os.environ["AI_LOOP_STATE_DIR"] = _tempfile.mkdtemp(prefix="ai-loop-state-")

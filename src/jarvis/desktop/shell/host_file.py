"""Single-file review on a desktop with a verified local user session."""

from ..remote.file_dialog import FileDialog as _FileDialog
from .companion_stats import _interactive


class FileDialog(_FileDialog):
    def __init__(self, parent, peer_name, acquire, current, *, viewer_pair=False):
        super().__init__(parent, peer_name, acquire, current,
                         interactive=_interactive, viewer_pair=viewer_pair)

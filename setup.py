"""Keep the desktop provisioning payload available in standalone wheels."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildDesktop(build_py):
    def run(self):
        self.force = True  # A reused build directory may contain an older release with newer mtimes.
        super().run()
        name = "Jarvis-Server-Linux.tar.gz"
        target = Path(self.build_lib) / "jarvis" / "desktop" / "assets" / name
        self.mkpath(str(target.parent))
        self.copy_file(name, str(target))


setup(include_package_data=False, cmdclass={"build_py": BuildDesktop})

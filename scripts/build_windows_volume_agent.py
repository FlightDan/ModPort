"""Rebuild the bundled AppContainer JVM component with a local JDK and ASM 9.9.1."""
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


def build(asm: Path) -> None:
    src = Path(__file__).resolve().parents[1] / 'src/modport/windows_java'
    private = 'META-INF/modport/'
    files = {
        'META-INF/MANIFEST.MF': (b'Manifest-Version: 1.0\r\n'
                                 b'Premain-Class: modport.windows.VolumeAgent\r\n'
                                 b'Can-Retransform-Classes: true\r\n\r\n'),
        'META-INF/ASM-LICENSE': (src / 'LICENSE').read_bytes(),
    }
    with ZipFile(asm) as library:
        for name in library.namelist():
            if name.startswith('org/objectweb/asm/') and name.endswith('.class'):
                files[private + name] = library.read(name)
    with tempfile.TemporaryDirectory() as directory:
        subprocess.run(['javac', '--release', '8', '-proc:none', '-cp', str(asm),
                        '-d', directory, str(src / 'VolumeAgent.java'), str(src / 'VolumeTransformer.java')],
                       check=True)
        for path in Path(directory).rglob('*.class'):
            name = path.relative_to(directory).as_posix()
            files[name if path.name == 'VolumeAgent.class' else private + name] = path.read_bytes()
    with ZipFile(src / 'volume-agent.jar', 'w') as jar:
        for name, data in sorted(files.items()):
            jar.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    build(Path(sys.argv[1]))

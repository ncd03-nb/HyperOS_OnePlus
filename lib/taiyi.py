"""Install the matched LiteRT QNN v73 libraries into the Taiyi port runtime."""

import hashlib
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


RUNTIME = Path('plugin/qcom_qnn_v2_36_0_v79/3/plugin-qcom_qnn-qcom_qnn_v2_36_0_v79-4.taiyi')
# Annibale OS4.0.6.0 Global and the matching V73 LiteRT suite verified on Ace 3V.
ORIGINAL_SHA256 = '0955db99e57065affc9e0bfb1b614ed68c7a4f8bb2992d11a281970b63ed1418'
LITERT_V73 = {
    'libQnnHtp.so': '3853ce078f855097e5d50eaf7f40e8bad8f6a8b1ebf003ad3c689960497fa966',
    'libQnnSystem.so': '8ca6d6d06497c665c8547a36eeb1464c075633bd78a7156e23cf979af2b7d37c',
    'libQnnHtpV73Stub.so': '14c3a2c644d2f1531a3e618a710917dbfc486fd696b1dc632e7735bb03c56526',
    'libQnnHtpV73Skel.so': '776ec143fe26389966babe8072d3f68b55c691518ac2999ad8687adac0d97976',
}


def install_qnn(assets, litert):
    runtime = assets / RUNTIME
    if not runtime.is_file():
        return 'OEM QNN archive absent'
    names = {f'lib/arm64-v8a/{name}': digest for name, digest in LITERT_V73.items()}
    with ZipFile(runtime) as archive:
        if names.keys() <= set(archive.namelist()) and all(
                hashlib.sha256(archive.read(name)).hexdigest() == digest for name, digest in names.items()):
            return 'QNN HTP v73 already installed'
    if hashlib.sha256(runtime.read_bytes()).hexdigest() != ORIGINAL_SHA256:
        return 'OEM QNN archive differs from the tested version'

    replacements = {}
    for name, digest in LITERT_V73.items():
        source = litert / name
        if not source.is_file():
            return f'Missing matching LiteRT library: {name}'
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            return f'LiteRT library differs from the tested version: {name}'
        replacements[f'lib/arm64-v8a/{name}'] = data

    with NamedTemporaryFile(dir=runtime.parent, prefix='.taiyi-', delete=False) as stream:
        staged = Path(stream.name)
    try:
        # Preserve the signed inner APK and taiyi_hash.json as supplied by the OEM.
        with ZipFile(runtime) as original, ZipFile(staged, 'w', ZIP_DEFLATED, compresslevel=4) as output:
            for item in original.infolist():
                if item.filename not in replacements:
                    output.writestr(item, original.read(item))
            for name, data in replacements.items():
                output.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED, compresslevel=4)
        with ZipFile(staged) as output:
            if output.testzip() is not None:
                raise ValueError('Repacked Taiyi QNN archive failed validation')
        staged.chmod(runtime.stat().st_mode & 0o777)
        staged.replace(runtime)
    finally:
        staged.unlink(missing_ok=True)
    return 'Installed matched QNN HTP v73 runtime from LiteRT'

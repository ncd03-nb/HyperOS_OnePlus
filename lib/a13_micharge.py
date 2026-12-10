"""Preserve rebuilt marble framework JARs while fixing the missing MiCharge HAL."""

import hashlib
import io
import re
import struct
import zipfile
import zlib

from a14_runtime_fixes import _dex_strings, _dex_tables, _method_code, _uleb


METHOD = (b'Lmiui/util/IMiCharge;', b'getMiChargePath', b'(Ljava/lang/String;)Ljava/lang/String;')
# Original V14.0.27.0.TMRCNXM code with DEX references resolved to symbols.
METHOD_SHA256 = 'e9cbfa0880427fc7db9daa954cc3e155a5fa3adf858e8449a9db348d734acded'
STRING_OPERANDS = (1, 9, 53, 60)
TYPE_OPERANDS = (3, 17, 55)
METHOD_OPERANDS = (5, 11, 19, 22, 25, 31, 34, 37, 40, 46, 57, 62, 66, 70, 74, 80)


def method_hash(words, strings, types, methods):
    digest = hashlib.sha256()
    words = words.copy()
    for operands, table in ((STRING_OPERANDS, strings), (TYPE_OPERANDS, types),
                            (METHOD_OPERANDS, methods)):
        for index in operands:
            symbol = table[words[index]]
            digest.update(b'\0'.join(symbol) if isinstance(symbol, tuple) else symbol)
            digest.update(b'\n')
            words[index] = 0
    digest.update(struct.pack('<83H', *words))
    return digest.hexdigest()


def patch_dex(data):
    # The OEM release can retain a stale SHA-1. Still require its DEX checksum
    # and verify the complete target instruction stream and catch table.
    types, methods = _dex_tables(data, verify_signature=False)
    offset = _method_code(data, types, methods, METHOD)
    if offset is None:
        return None
    if not offset:
        raise ValueError('MiCharge method has no code')
    registers, inputs, outputs, tries, debug, count = struct.unpack_from('<4H2I', data, offset)
    if (registers, inputs, outputs, tries, count) != (8, 2, 5, 2, 83):
        raise ValueError('Unexpected MiCharge code item layout')
    start = offset + 16
    words = list(struct.unpack_from('<83H', data, start))
    try_offset = start + count * 2 + 2
    first, length, handler, second, length2, handler2 = struct.unpack_from('<IHHIHH', data, try_offset)
    strings = _dex_strings(data)
    empty = strings.index(b'')
    if empty >= 65536:
        raise ValueError('MiCharge empty string does not fit const-string')
    already_patched = words[7:9] == [0x021A, empty] and first == 9 and debug == 0
    original = words[:7] + [0x0212] + words[9:45] + [0] + words[45:] if already_patched else words
    if (first, length, handler, second, length2) != (9 if already_patched else 8, 35, 1, 52, 24):
        raise ValueError('Unexpected MiCharge protected ranges')
    pos = try_offset + 16
    handler_count, cursor = _uleb(data, pos)
    typed_count, cursor = _uleb(data, cursor)
    exception, cursor = _uleb(data, cursor)
    catch, cursor = _uleb(data, cursor)
    finally1, cursor = _uleb(data, cursor)
    if cursor - pos != handler2:
        raise ValueError('Unexpected MiCharge catch handler offset')
    fallback_count, cursor = _uleb(data, cursor)
    finally2, _ = _uleb(data, cursor)
    if ((handler_count, typed_count, catch, finally1, fallback_count, finally2) != (2, 127, 51, 49, 0, 49)
            or types[exception] != b'Ljava/lang/Exception;'
            or method_hash(original, strings, types, methods) != METHOD_SHA256):
        raise ValueError('Unexpected MiCharge instructions or exception handlers')
    if already_patched:
        return data
    # Add a code unit for const-string and reclaim the NOP just before release().
    # Only the first try range moves, so the existing catches keep their targets.
    updated = words[:7] + [0x021A, empty] + words[8:44] + words[45:]
    patched = bytearray(data)
    struct.pack_into('<83H', patched, start, *updated)
    struct.pack_into('<I', patched, offset + 8, 0)  # Stale debug info for this method only.
    struct.pack_into('<I', patched, try_offset, 9)
    patched[12:32] = hashlib.sha1(patched[32:]).digest()
    struct.pack_into('<I', patched, 8, zlib.adler32(patched[12:]))
    return bytes(patched)


def patch_framework(jar):
    with zipfile.ZipFile(io.BytesIO(jar)) as source:
        names = source.namelist()
        if len(names) != len(set(names)) or any(
                name.upper().startswith('META-INF/') and
                name.upper().endswith(('.SF', '.RSA', '.DSA', '.EC')) for name in names):
            raise ValueError('Signed or ambiguous MiCharge framework JAR')
        results = []
        for name in names:
            if re.fullmatch(r'classes\d*\.dex', name):
                original = source.read(name)
                patched = patch_dex(original)
                if patched is not None:
                    results.append((name, original, patched))
        if len(results) != 1:
            raise ValueError('Expected one MiCharge method in the framework JAR')
        name, original, patched = results[0]
        if original == patched:
            return jar
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as destination:
            destination.comment = source.comment
            for entry in source.infolist():
                destination.writestr(entry, patched if entry.filename == name else source.read(entry))
        return buffer.getvalue()

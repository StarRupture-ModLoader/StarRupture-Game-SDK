"""Read an executable's RSDS CodeView identity and hash it with a paired PDB."""
from __future__ import annotations
import hashlib, json, struct, sys, uuid
from pathlib import Path

def pe_identity(path: Path) -> dict:
    data = path.read_bytes()
    if data[:2] != b"MZ": raise ValueError(f"not an MZ image: {path}")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe+4] != b"PE\0\0": raise ValueError(f"missing PE signature: {path}")
    machine, sections, stamp, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe+4)
    opt = pe+24
    magic = struct.unpack_from("<H", data, opt)[0]
    dd_off = opt + (112 if magic == 0x20B else 96 if magic == 0x10B else 0)
    if not dd_off: raise ValueError(f"unsupported optional header: {magic:#x}")
    debug_rva, debug_size = struct.unpack_from("<II", data, dd_off + 6*8)
    sec_off = opt + opt_size
    sec_rows = []
    for i in range(sections):
        at = sec_off + i*40
        name = data[at:at+8].split(b"\0",1)[0].decode("ascii", "replace")
        vsize, va, raw_size, raw = struct.unpack_from("<IIII", data, at+8)
        sec_rows.append((name, va, max(vsize,raw_size), raw))
    def raw_offset(rva: int) -> int:
        for _, va, size, raw in sec_rows:
            if va <= rva < va+size: return raw + rva-va
        if rva < sec_off: return rva
        raise ValueError(f"unmapped RVA {rva:#x}")
    directory = raw_offset(debug_rva)
    result = []
    for off in range(directory, directory+debug_size, 28):
        _, _, _, _, kind, size, _, raw = struct.unpack_from("<IIHHIIII", data, off)
        if kind == 2 and data[raw:raw+4] == b"RSDS" and size >= 24:
            guid = uuid.UUID(bytes_le=data[raw+4:raw+20])
            age = struct.unpack_from("<I", data, raw+20)[0]
            # The embedded path can disclose a developer account or local install.
            result.append({"guid":str(guid),"age":age})
    if not result: raise ValueError(f"no RSDS CodeView record: {path}")
    return {"length":len(data),"sha256":hashlib.sha256(data).hexdigest(),"machine":f"0x{machine:04x}","peTimestamp":f"0x{stamp:08x}","codeview":result}

def sha256(path: Path) -> str:
    digest=hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda:f.read(8*1024*1024),b""): digest.update(block)
    return digest.hexdigest()

if __name__ == "__main__":
    if len(sys.argv) not in (2,3): raise SystemExit("usage: pe_pdb_identity.py executable [pdb]")
    exe=Path(sys.argv[1]); data=pe_identity(exe)
    if len(sys.argv)==3:
        pdb=Path(sys.argv[2]); data["pdb"]={"name":pdb.name,"length":pdb.stat().st_size,"sha256":sha256(pdb)}
    print(json.dumps(data,indent=2))

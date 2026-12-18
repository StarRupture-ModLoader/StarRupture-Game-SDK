"""Extract exact LF_ENUM/LF_ENUMERATE records and forward-reference flags from an MSF 7 PDB TPI stream."""
from __future__ import annotations
import argparse, array, json, struct, uuid
from pathlib import Path

class MsfPdb:
    def __init__(self,path:Path):
        self.path=path
        self.f=path.open('rb')
        h=self.f.read(56)
        if len(h)!=56 or not h.startswith(b'Microsoft C/C++ MSF 7.00'):
            raise ValueError('unsupported PDB/MSF signature')
        self.block_size,_,_,directory_size,_,block_map=struct.unpack_from('<6I',h,32)
        self.f.seek(block_map*self.block_size)
        block_count=(directory_size+self.block_size-1)//self.block_size
        directory_blocks=struct.unpack('<'+'I'*block_count,self.f.read(4*block_count))
        directory=b''.join(self.block(b) for b in directory_blocks)[:directory_size]
        stream_count=struct.unpack_from('<I',directory)[0]
        self.sizes=struct.unpack_from('<'+'I'*stream_count,directory,4)
        pos=4+4*stream_count
        self.stream_blocks=[]
        for size in self.sizes:
            count=0 if size==0xffffffff else (size+self.block_size-1)//self.block_size
            self.stream_blocks.append(struct.unpack_from('<'+'I'*count,directory,pos) if count else ())
            pos+=4*count
        info=self.stream(1)
        self.identity={'guid':str(uuid.UUID(bytes_le=info[12:28])),'age':struct.unpack_from('<I',info,8)[0]}
        self.tpi=self.stream(2)
        self.header_size,self.first,self.last=struct.unpack_from('<III',self.tpi,4)
        self.offsets=array.array('I')
        pos=self.header_size
        while len(self.offsets)<self.last-self.first:
            self.offsets.append(pos)
            pos+=2+struct.unpack_from('<H',self.tpi,pos)[0]
        if pos != len(self.tpi): raise ValueError(f'TPI record walk ended at {pos}, stream size {len(self.tpi)}')
    def block(self,index):
        self.f.seek(index*self.block_size)
        return self.f.read(self.block_size)
    def stream(self,index):
        return b''.join(self.block(b) for b in self.stream_blocks[index])[:self.sizes[index]]
    def close(self):
        """Close the backing PDB file after its streams have been read."""
        self.f.close()
    def record(self,index):
        if index < self.first or index >= self.last: return b''
        pos=self.offsets[index-self.first]
        length=struct.unpack_from('<H',self.tpi,pos)[0]
        return self.tpi[pos+2:pos+2+length]
    @staticmethod
    def number(data,pos):
        leaf=struct.unpack_from('<H',data,pos)[0]
        if leaf < 0x8000: return leaf,pos+2,'small'
        formats={0x8000:('<b',1,'I1'),0x8001:('<h',2,'I2'),0x8002:('<H',2,'UI2'),0x8003:('<i',4,'I4'),0x8004:('<I',4,'UI4'),0x8009:('<q',8,'I8'),0x800a:('<Q',8,'UI8')}
        if leaf not in formats: raise ValueError(f'unsupported numeric leaf {leaf:#x}')
        fmt,size,kind=formats[leaf]
        return struct.unpack_from(fmt,data,pos+2)[0],pos+2+size,kind
    def enum_field_list(self,index,seen=None):
        seen=set() if seen is None else seen
        if not index or index in seen:return []
        seen.add(index)
        rec=self.record(index)
        if not rec or struct.unpack_from('<H',rec)[0]!=0x1203:return []
        entries=[]; pos=2
        while pos+2<=len(rec):
            if rec[pos]>=0xf0:
                pos+=max(1,rec[pos]&15); continue
            leaf=struct.unpack_from('<H',rec,pos)[0]
            if leaf==0x1502:
                attributes=struct.unpack_from('<H',rec,pos+2)[0]
                value,end,kind=self.number(rec,pos+4)
                stop=rec.index(0,end)
                name=rec[end:stop].decode('utf-8','replace')
                entries.append({'name':name,'value':str(value),'numericLeaf':kind,'attributes':attributes})
                pos=stop+1
            elif leaf==0x1404:
                continuation=struct.unpack_from('<I',rec,pos+4)[0]
                entries.extend(self.enum_field_list(continuation,seen))
                pos+=8
            else:
                raise ValueError(f'unparsed enum field record {leaf:#x} at {pos} in TPI {index:#x}')
        return entries
    @staticmethod
    def primitive(index):
        types={0x10:('int8',1,True),0x20:('unsigned char',1,False),0x11:('short',2,True),0x21:('unsigned short',2,False),0x12:('long',4,True),0x22:('unsigned long',4,False),0x13:('long long',8,True),0x23:('unsigned long long',8,False),0x68:('int8',1,True),0x69:('uint8',1,False),0x72:('int16',2,True),0x73:('uint16',2,False),0x74:('int32',4,True),0x75:('uint32',4,False),0x76:('int64',8,True),0x77:('uint64',8,False)}
        return types.get(index&0xff)
    def underlying(self,index,depth=0):
        if depth>16:return None
        prim=self.primitive(index)
        if prim:return {'type':prim[0],'size':prim[1],'signed':prim[2],'typeIndex':hex(index)}
        rec=self.record(index)
        if rec:
            leaf=struct.unpack_from('<H',rec)[0]
            if leaf==0x1001:return self.underlying(struct.unpack_from('<I',rec,2)[0],depth+1)
            if leaf==0x150a:return self.underlying(struct.unpack_from('<I',rec,2)[0],depth+1)
        return {'type':'unresolved','size':None,'signed':None,'typeIndex':hex(index)}
    def enums(self):
        for index in range(self.first,self.last):
            rec=self.record(index)
            if not rec or struct.unpack_from('<H',rec)[0]!=0x1507:continue
            count,props,underlying,field=struct.unpack_from('<HHII',rec,2)
            pos=14
            end=rec.index(0,pos)
            name=rec[pos:end].decode('utf-8','replace')
            pos=end+1
            unique=''
            if props&0x200 and pos<len(rec): unique=rec[pos:].split(b'\0',1)[0].decode('utf-8','replace')
            members=self.enum_field_list(field) if field else []
            yield {'kind':'enum','recordTypeIndex':hex(index),'name':name,'uniqueName':unique,'memberCountDeclared':count,'memberCountExtracted':len(members),'properties':f'0x{props:04x}','forwardReference':bool(props&0x80),'codeViewLocalScopeFlag':bool(props&0x100),'scopedSyntax':None,'scopedSyntaxAvailable':False,'complete':not bool(props&0x80) and len(members)==count,'underlying':self.underlying(underlying),'underlyingTypeIndex':hex(underlying),'fieldListTypeIndex':hex(field),'members':members}

def main():
    ap=argparse.ArgumentParser();ap.add_argument('pdb');ap.add_argument('output');args=ap.parse_args()
    pdb=MsfPdb(Path(args.pdb)); out=Path(args.output)
    count=0
    with out.open('w',encoding='utf-8',newline='\n') as f:
        f.write(json.dumps({'kind':'pdb','identity':pdb.identity,'recordRange':[pdb.first,pdb.last]},separators=(',',':'))+'\n')
        for item in pdb.enums():f.write(json.dumps(item,separators=(',',':'),ensure_ascii=False)+'\n');count+=1
    print(json.dumps({'identity':pdb.identity,'enumRecords':count,'output':str(out),'tpiBytes':len(pdb.tpi)}))
if __name__=='__main__':main()


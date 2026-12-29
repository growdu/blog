'use strict';
// Input boundaries come from pg_logical_slot_get_binary_changes, not TCP.
function parsePayload(raw,stream=false,parallel=false){
  const hex=raw.trim().replace(/^\\x/,'').replace(/\s+/g,'');
  if(!/^[\da-f]+$/i.test(hex)||hex.length%2||hex.length>131072)throw Error('请输入完整十六进制字节，单条最多 64 KiB');
  const bytes=Uint8Array.from(hex.match(/../g),x=>parseInt(x,16)),fields=[];
  const utf8=new TextDecoder('utf-8',{fatal:true});
  let i=0;
  function read(name,n,format){
    if(i+n>bytes.length)throw Error('偏移 '+i+' 的 '+name+' 缺少 '+(i+n-bytes.length)+' 字节');
    const value=format(bytes.subarray(i,i+n));
    fields.push({offset:i,name,n,value:String(value),hex:hex.slice(i*2,(i+n)*2)});
    i+=n;
    return value;
  }
  const num=(name,n=4)=>read(name,n,b=>b.reduce((v,x)=>v*256+x,0));
  const code=name=>read(name,1,b=>String.fromCharCode(b[0]));
  const time=name=>read(name,8,b=>new DataView(b.buffer,b.byteOffset,8).getBigInt64(0));
  const lsn=name=>read(name,8,b=>[0,4].map(k=>new DataView(b.buffer,b.byteOffset,8).getUint32(k).toString(16).toUpperCase()).join('/'));
  function str(name){
    const j=bytes.indexOf(0,i);
    if(j<0)throw Error('偏移 '+i+' 缺少字符串终止符');
    return read(name,j-i+1,b=>utf8.decode(b.subarray(0,-1)));
  }
  function tuple(){
    const count=num('列数',2);
    for(let k=1;k<=count;k++){
      const tag=code('列 '+k+' · n 空 / u 沿用 / t 文本 / b 二进制');
      if('tb'.includes(tag))read('列 '+k,num('字节数'),b=>tag==='t'?utf8.decode(b):'二进制');
      else if(!'nu'.includes(tag))throw Error('偏移 '+(i-1)+' 列标记错误');
    }
  }
  const type=code('消息类型');
  if(stream && 'RIUDTYM'.includes(type))num('片段内 XID');
  if('RIUD'.includes(type))num('关系 OID');
  switch(type){
    case 'B': lsn('结束记录');time('提交时间 µs');num('XID');break;
    case 'C':num('标志',1);lsn('提交');lsn('结束');time('提交时间 µs');break;
    case 'R':{
      str('模式');str('表');code('复制身份');
      const count=num('列数',2);
      for(let k=0;k<count;k++){
        num('键标志',1);str('列名');num('类型 OID');num('typmod 原始值');
      }
      break;
    }
    case 'I':case 'U':case 'D':{
      let tag=code('元组 · K 键 / O 旧 / N 新');
      if(type!=='I' && 'KO'.includes(tag)){
        tuple();
        if(type==='D')break;
        tag=code('新元组 N');
      }
      if(type==='D'||tag!=='N')throw Error('偏移 '+(i-1)+' 元组标记错误');
      tuple();break;
    }
    case 'T':{
      const count=num('关系数');num('选项',1);
      for(let k=0;k<count;k++)num('关系 OID');
      break;
    }
    case 'Y':num('类型 OID');str('模式');str('类型名');break;
    case 'O':lsn('来源提交');str('来源名');break;
    case 'M':num('标志',1);lsn('位置');str('前缀');read('内容',num('长度'),()=> '原始字节');break;
    case 'S':num('XID');num('首段',1);break;
    case 'E':break;
    case 'c':num('XID');num('标志',1);lsn('提交');lsn('结束');time('时间 µs');break;
    case 'A':num('XID');num('子事务');if(parallel){lsn('回滚');time('时间 µs')}break;
    case 'b':case 'P':case 'p':case 'K':case 'r':
      if(type!=='b')num('标志',1);
      lsn(type==='K'?'提交':'准备');lsn('结束');time('时间 µs');
      if(type==='r')time('回滚时间 µs');
      num('XID');str('GID');break;
    default:throw Error('未识别的消息类型 '+type);
  }
  if(i!==bytes.length)throw Error('偏移 '+i+' 后存在未消费的字节');
  fields[0].value=type;
  return {type,fields};
}

// PG18.7 capture.sh, repeated x bytes compressed here.
const capturedWire=[
  "42000000000175e7d0000306c2208bbabe000002f3",
  "52000040007075626c6963007469636b6574006400020169640000000017ffffffff006e6f74650000000019ffffffff",
  "49000040004e00027400000001317400000003e6b5b7",
  "55000040004e00027400000001316e",
  "44000040004b00027400000001316e",
  "52000040007075626c6963007469636b6574006400020169640000000017ffffffff006e6f74650000000019ffffffff",
  "54000000010000004000",
  "4300000000000175e7d0000000000175e940000306c2208bbabe",
  "420000000001760428000306c2208bbf13000002f4",
  "52000040007075626c6963007469636b6574006400020169640000000017ffffffff006e6f74650000000019ffffffff",
  "49000040004e00027400000001327400001770"+ "78".repeat(6000)+"",
  "430000000000017604280000000001760458000306c2208bbf13",
  "420000000001760538000306c2208bbfd2000002f5",
  "55000040004b00027400000001326e4e000274000000013375",
  "430000000000017605380000000001760568000306c2208bbfd2"
];
const payloadLines={B:54,R:673,I:417,U:478,D:547,T:583,C:78,Y:723,O:374,M:640,S:1061,E:1095,c:1104,A:1158,b:116,P:187,p:353,K:237,r:293};
function wireFrames(step,option){
  const events=capturedWire.slice([0,8,12][option],[8,12,15][option]);
  const notes={B:'记录 XID 和最终位置，开启事务。',R:'按远端关系 OID 缓存列定义，允许后续消息刷新。',I:'新元组用 N 开头。观察文本字段的字节数。',U:'比较 n 和 u。前者写入 NULL，后者沿用未修改的外部值。',D:'K 携带旧键，按复制身份定位行。',T:'关系数在前，选项位和一组 OID 在后。',C:'记录结束位置。目标端应先提交业务和进度，再确认。'};
  for(const raw of events){
    const {type,fields}=parsePayload(raw);
    step(2,type,type+' · '+raw.length/2+' 字节',notes[type],payloadLines[type],{
      raw,lanes:[['报文',type],['字段数',fields.length],['事务',type==='C'?'已提交':'处理中']]});
  }
}
function toastFrames(step,option,total=6000){
  const emit=(stage,text,line,parts,tuple)=>step(1,stage,stage,text,line,{lanes:[['外部值',total+' B'],['已收分片',parts],['协议',tuple]]});
  emit('读取记录','假设未压缩且外置，按常见 8 KiB 页配置每片最多 1996 字节。',948,0,'等待');
  if(option===1)return emit('沿用旧值','只改键，旧外部值未改变。u 不携带值长度或正文。',767,0,'u');
  const count=Math.ceil(total/1996);
  for(let i=0;i<count;i++){
    if(option===2&&i===1)return emit('缺片停止','人为删去序号 1。重组必须拒绝不完整的值，不能自行拼接。',5103,i,'不输出');
    emit('分片 '+i,'按 valueid 和序号缓存 '+Math.min(1996,total-i*1996)+' 字节。',5103,i+1,'等待');
  }
  emit('重组','在主行中替换外部引用，按原顺序恢复。',5186,count,'等待');
  emit('写入元组','一个文本字段承载全部字节，回调完成后重置缓存。',5377,0,'t · '+total+' B');
}
if(typeof module!=='undefined' && module.exports) module.exports={parsePayload};

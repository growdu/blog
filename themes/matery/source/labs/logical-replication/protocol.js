// PG18 pgoutput v1, text columns, REPLICA IDENTITY FULL. No transport envelope.
const actions = {I:'INSERT', U:'UPDATE', D:'DELETE', X:'无行消息'};
// Captured from the accompanying PG18 SQL lab on fc1dbe144d2.
const captured = {
  "I": "49000040004e00027400000001317400000003313230",
  "U": "55000040004f000274000000013174000000033132304e00027400000001317400000003313530",
  "D": "44000040004f00027400000001317400000003313530"
};
const filterCases = [[80,120],[150,90],[120,150],[90,80]];

function filterResult(before, after) {
  const was = before >= 100, now = after >= 100;
  const kind = was ? (now ? 'U' : 'D') : (now ? 'I' : 'X');
  const reason = {
    I:'旧行在范围外，报表库没有这笔订单。新行第一次进入范围，必须插入。',
    D:'新行离开范围。发布端保留订单，报表库必须删除旧行。',
    U:'两次都满足条件，订阅端已有这行，更新即可。',
    X:'两次都不满足条件。只有这一行变化时，普通非流式路径连 BEGIN 也可以省掉。'
  }[kind];
  return {was, now, kind, reason};
}

function filterFrames(step,before,after) {
  const {was,now,kind,reason}=filterResult(before,after);
  const action=actions[kind];
  step(0,'写入','发布端只执行一次 UPDATE',
    '订单 1 的金额从 '+before+' 改为 '+after+'。只发布 amount ≥ 100 的行。假定订阅已同步，旧行'+(was?'在':'不在')+'订阅端。',9361,
    {pub:String(before),sub:was?String(before):'无订单',slot:'正常'});
  step(1,'解码','从 WAL 还原新旧行',
    '此处已提交。REPLICA IDENTITY FULL 给出旧行，解码层看到的操作仍是 UPDATE。',1017,
    {pub:String(after),buffer:'UPDATE'});
  step(1,'旧行',before+' ≥ 100 ？'+(was?' 是':' 否'),
    '旧行决定订阅端原本是否应该有这笔订单。记下 old_matched，再判断新行。',1422,
    {buffer:'旧 '+(was?'✓':'×')});
  step(1,'新行',after+' ≥ 100 ？'+(now?' 是':' 否'),
    '新行决定提交后报表库是否应该保留这笔订单。先选出你的预测，再看下一步。',1432,
    {buffer:(was?'✓':'×')+' → '+(now?'✓':'×')});
  step(1,'选择',action,reason,{I:1452,D:1466,U:1473,X:1439}[kind],{buffer:action});
  if(kind==='X') return;
  step(2,'编码',kind+' · '+action,
    '下面可以逐段读这条消息。示例省略外层 CopyData、事务边界和关系描述，FULL 模式用 O 标记旧行，用 N 标记新行。',
    {I:417,D:547,U:478}[kind],{wire:kind+' · '+action,buffer:'空'});
  step(4,'提交','订阅端'+(now?'读到 '+after:'查不到订单 1'),
    '假定本地事务正常提交。用发布端带 WHERE 的查询和订阅端全表结果对账。两端整表行数可以不同。',2304,
    {sub:now?String(after):'无订单',worker:'已提交',wire:'C · COMMIT'});
}

// Encode the illustrative example. The reader below also accepts real pgoutput data.
function encodeRow(before,after) {
  const {kind}=filterResult(before,after);
  if(kind==='X') return '';
  const data=[kind.charCodeAt(0),0,0,0x40,0]; // example relation OID 16384
  function tuple(tag,amount) {
    data.push(tag.charCodeAt(0),0,2);
    for(const value of ['1',String(amount)]) {
      data.push(116,0,0,0,value.length,...new TextEncoder().encode(value));
    }
  }
  if(kind!=='I') tuple('O',before);
  if(kind!=='D') tuple('N',after);
  return data.map(b=>b.toString(16).padStart(2,'0')).join('');
}

function readRow(raw) {
  const hex=raw.trim().replace(/^\\x/,'').replace(/\s/g,'').toLowerCase();
  if (!/^(?:[a-f0-9]{2})+$/.test(hex)) throw Error('每个字节需要两个十六进制字符。');
  const data=Uint8Array.from(hex.match(/../g),b=>parseInt(b,16));
  let offset=0;
  const fields=[];
  function take(name,n,format) {
    if(n>data.length-offset) throw Error('偏移 '+offset+' 缺少数据，检查是否复制了完整的一行。');
    const bytes=data.slice(offset,offset+n);
    const value=format(bytes);
    fields.push({name,offset,n,value,hex:hex.slice(offset*2,(offset+n)*2)});
    offset+=n;
    return value;
  }
  const uint=b=>b.reduce((v,x)=>256*v+x,0);
  const char=b=>String.fromCharCode(b[0]);
  const kind=take('消息',1,char);
  if(!['I','U','D'].includes(kind)) throw Error('请选择 I、U 或 D 行消息，去掉 B、R、C 和外层报文。');
  fields[0].value=actions[kind];
  take('远端表 OID',4,uint);
  function tuple(tag) {
    const side=tag==='O'?'旧':'新';
    if(take(side+'行标记',1,char)!==tag) throw Error('期望 '+tag+'，请使用 FULL 模式、协议 v1 和示例表。');
    if(take(side+'行列数',2,uint)!==2) throw Error('此处只解析 id、amount 两列。');
    for(const col of ['id','amount']) {
      const label=side+'行 '+col;
      if(take(label+' 格式',1,char)!=='t') throw Error('只支持非空文本列，确认 binary=false。');
      const size=take(label+' 长度',4,uint);
      const str=take(label,size,b=>new TextDecoder('utf-8',{fatal:true}).decode(b));
      if(!/^-?\d+$/.test(str)) throw Error('示例的两列均为整数。');
    }
  }
  if(kind!=='I') tuple('O');
  if(kind!=='D') tuple('N');
  if(offset!==data.length) throw Error('末尾还有数据。请只贴一条消息。');
  return fields;
}

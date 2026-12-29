// Offline pgoutput v1 transaction summaries. One hex payload per line.
const {parsePayload}=require('../../themes/matery/source/labs/logical-replication/wire.js');
const {createInterface}=require('node:readline');

async function consume(lines,emit){
  const relations=new Map();
  let tx;
  for await(const raw of lines){
    const {type,fields}=parsePayload(raw);
    const get=name=>fields.find(f=>f.name===name).value;
    if(type==='B'){
      if(tx)throw Error('重复 BEGIN');
      tx={xid:get('XID'),commit:get('结束记录'),changes:[]};
    }else if(!tx)throw Error('缺少 BEGIN');
    else if(type==='R'){
      relations.set(get('关系 OID'),[get('模式'),get('表')]);
    }else if('IUDT'.includes(type)){
      for(const {value} of fields.filter(f=>f.name==='关系 OID')){
        const table=relations.get(value);
        if(!table)throw Error('缺少 Relation '+value);
        tx.changes.push({type,table});
      }
    }else if(type==='C'){
      if(tx.commit!==get('提交'))throw Error('提交位置不匹配');
      await emit({...tx,end:get('结束')});
      tx=undefined;
    }else throw Error('示例不支持 '+type);
  }
  if(tx)throw Error('缺少 COMMIT');
}
module.exports=consume;
if(require.main===module){
  consume(createInterface({input:process.stdin}),tx=>console.log(JSON.stringify(tx)))
    .catch(e=>{console.error(e.message);process.exitCode=1;process.stdin.destroy()});
}

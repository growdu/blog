'use strict';
// 认流与确认 —— 轨迹逻辑
module.exports = function run(n, value, step) {
      const state={'查表':'未查','方向':'—','ct->status':'—','skb ctinfo':'—','哈希表':n?'有条目':'无条目'};
      step(0,'从包头抽出五元组',n===2?'源和目的对调，正好是条目的 reply tuple。':n?'和首包是同一组地址与端口。':'conntrack 的查表钩子注册在 PRE_ROUTING，优先级 -200。',state);
      if (!n) {
        state['查表']='未命中';
        step(1,'按哈希查全局表','表里没有这个五元组，查找返回空。',state);
        state['方向']='ORIGINAL'; state['ct->status']='0';
        step(2,'新建未确认条目','新条目 status 从 0 开始，既没有 IPS_SEEN_REPLY 也没有 IPS_CONFIRMED。',state);
        state['skb ctinfo']='IP_CT_NEW';
        step(3,'按方向与 status 定 ctinfo','原始方向且没见过回复包，只能是 IP_CT_NEW。',state);
        step(4,'把条目挂到 skb 上','条目此刻只跟着这个 skb；查表会跳过未确认的条目，别的 CPU 还看不到它。',state);
        state['ct->status']='IPS_CONFIRMED'; state['哈希表']='有条目';
        step(6,'POST_ROUTING 确认条目','nf_conntrack_confirm 发现它未确认，才插进哈希表并置 IPS_CONFIRMED。',state);
        return 'IP_CT_NEW';
      }
      state['查表']='命中'; state['方向']=n===2?'REPLY':'ORIGINAL';
      state['ct->status']=n===2?'IPS_CONFIRMED':'IPS_SEEN_REPLY|IPS_CONFIRMED';
      step(1,'按哈希查全局表',n===2?'命中的是 IP_CT_DIR_REPLY 那一半。':'条目已确认，在哈希表里查得到。',state);
      state['skb ctinfo']=n===2?'IP_CT_ESTABLISHED_REPLY':'IP_CT_ESTABLISHED';
      step(3,'按方向与 status 定 ctinfo',n===2?'回复方向不看 status，直接是 IP_CT_ESTABLISHED_REPLY。':'原始方向且 IPS_SEEN_REPLY 已置位，是 IP_CT_ESTABLISHED。',state);
      step(4,'把条目挂到 skb 上','还是同一个条目，只是引用计数加一。',state);
      if (n===2) {
        state['ct->status']='IPS_SEEN_REPLY|IPS_CONFIRMED';
        step(5,'置上 IPS_SEEN_REPLY','test_and_set_bit 之前是 0 才发 IPCT_REPLY 事件，所以只发一次。',state);
      }
      step(6,'POST_ROUTING 不再确认',n===2?'条目已确认；即使走到 __nf_conntrack_confirm，非原始方向也在开头直接返回 NF_ACCEPT。':'条目早已确认，nf_conntrack_confirm 不会进 __nf_conntrack_confirm。',state);
      return state['skb ctinfo'];
    };

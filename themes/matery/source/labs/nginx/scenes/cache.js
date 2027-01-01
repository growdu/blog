'use strict';
// 响应缓存过期 —— 轨迹逻辑
module.exports = function run(n, now, step) {
      const state={'valid_sec':10,'now':now,'过期':'待检查','处理':'待定'};
      step(0,'命中磁盘文件','文件存在不代表内容仍在有效期内。',state);
      const expired=state.valid_sec<now;
      state['过期']=expired?'是':'否';
      step(1,'核对秒级时间戳','恰好相等时这个过期条件还不成立。',state);
      state['处理']=!expired?'返回新鲜副本':n?'返回旧副本':'回源更新';
      step(expired?2:3,'选择响应来源',!expired?'直接使用缓存。':n?'已有请求负责更新，当前请求可用旧数据。':'向上游请求新内容。',state);
      return state['处理'];
    };

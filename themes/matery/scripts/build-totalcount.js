'use strict';

// Hexo renders hundreds of footers per generation. Keep hexo-wordcount's
// language rules and rounding, but invalidate the aggregate on every rebuild.
let total;
hexo.extend.filter.register('before_generate', () => { total = undefined; });
hexo.extend.helper.register('build_totalcount', function (site) {
  return total ??= this.totalcount(site);
});

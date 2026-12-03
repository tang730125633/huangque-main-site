/* Read the current work's public gallery data, using a temporary Chrome profile. */
const fs = require('node:fs');

async function main() {
  const { link, id, site, ip, renderer } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const puppeteer = require(require.resolve('puppeteer-core', { paths: [renderer] }));
  const target = new URL(link);
  const host = site === 'douyin' ? 'www.douyin.com' : 'www.xiaohongshu.com';
  if (target.protocol !== 'https:' || target.hostname !== host || target.port || target.username || target.password) {
    throw new Error('作品原站地址无效');
  }
  const browser = await puppeteer.launch({
    executablePath: '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    headless: true, pipe: true, args: ['--disable-sync', '--disable-background-networking',
      '--no-proxy-server', '--disable-quic', '--no-first-run', '--disable-extensions',
      '--host-resolver-rules=MAP '+host+' '+ip+', MAP * ~NOTFOUND'],
  });
  let requests = 0;
  try {
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on('request', r => {
      const u = new URL(r.url());
      const ok = u.origin === target.origin && r.method() === 'GET' && requests < 35 &&
        ['document','script','fetch','xhr'].includes(r.resourceType());
      if (ok) requests++;
      (ok ? r.continue() : r.abort()).catch(() => {});
    });
    await page.goto(link, { waitUntil: 'domcontentloaded', timeout: 20000 });
    const read = (id, site) => {
      if (site === 'xhs') {
        const n = window.__INITIAL_STATE__?.note?.noteDetailMap?.[id]?.note;
        if (n?.noteId === id && n.imageList?.length) {
          return {noteId:id,type:n.type,title:n.title,desc:n.desc,imageList:n.imageList};
        }
        return null;
      }
      for (const script of document.scripts) {
        const raw = script.textContent;
        if (!raw.includes(id) || !raw.includes('images')) continue;
        const match = raw.match(/^self\.__pace_f\.push\((.*)\)\s*;?$/s);
        if (!match) continue;
        let tree;
        try {
          const chunk = JSON.parse(match[1])[1];
          tree = JSON.parse(chunk.slice(chunk.indexOf(':') + 1));
        } catch { continue; }
        const stack = [tree];
        while (stack.length) {
          const item = stack.pop();
          if (!item || typeof item !== 'object') continue;
          if (item.awemeId === id && Array.isArray(item.images) && item.images.length) {
            return {awemeId:id, desc:item.desc, images:item.images.map(im => ({
              uri:im.uri, width:im.width, height:im.height, urlList:im.urlList, downloadUrlList:im.downloadUrlList,
              livePhotoType:im.livePhotoType,
              video:im.video && {playAddr:im.video.playAddr,duration:im.video.duration},
            }))};
          }
          stack.push(...Object.values(item));
        }
      }
      return null;
    };
    await page.waitForFunction(read,{timeout:12000},id,site);
    const note = await page.evaluate(read,id,site);
    process.stdout.write(JSON.stringify({note, requests}));
  } finally {
    await browser.close();
  }
}
main().catch(() => { process.stderr.write('公开作品页未提供可核对的图集，或此环境缺少 Chrome / Puppeteer'); process.exitCode=1; });

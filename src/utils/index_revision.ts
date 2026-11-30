// 索引版本号：索引刷新即自增，供歌单缓存判断是否过期。
let revision = 0;

export function bumpIndexRevision(): void {
  revision += 1;
}

export function getIndexRevision(): number {
  return revision;
}

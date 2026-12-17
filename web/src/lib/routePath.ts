/**
 * 地址 → 页面：去掉 query / hash，再剥掉 `/s/<scope>` 作用域前缀。
 *
 * 作用域别名（`/s/workbuddy-cn/accounts`）与短地址（`/accounts`）指向同一个页面，
 * 任何「这是哪一页」的判断都必须走这里。否则 `/s/<scope>/gateway` 这种带前缀的
 * 专注页会被当成主站，「返回主站」反而把你推回网关。
 */
export function modulePathOf(location: string): string {
  const path = location.split(/[?#]/)[0] ?? location;
  const scoped = /^\/s\/[^/]+(\/.*)?$/.exec(path);
  return scoped ? (scoped[1] ?? "/") : path;
}

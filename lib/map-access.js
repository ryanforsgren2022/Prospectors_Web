export const WESTERN_MAP = 'prospectors';
export const MIDWEST_MAP = 'prospectors-midwest';

export const MIDWEST_STATES = Object.freeze([
  'il', 'in', 'ia', 'ks', 'mi', 'mn',
  'mo', 'ne', 'nd', 'oh', 'sd', 'wi'
]);

export function mapForPath(pathname) {
  return pathname === '/midwest' || pathname.startsWith('/midwest/')
    ? MIDWEST_MAP
    : WESTERN_MAP;
}

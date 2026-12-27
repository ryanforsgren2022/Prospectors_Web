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

export function hasMapAccess(access, data, expectedMap) {
  return Boolean((expectedMap === WESTERN_MAP || expectedMap === MIDWEST_MAP) &&
    access?.userId && access.userId === data?.userId &&
    access.map === expectedMap && Array.isArray(data.maps) &&
    data.maps.includes(WESTERN_MAP) && data.maps.includes(expectedMap));
}

import { MIDWEST_MAP, MIDWEST_STATES, WESTERN_MAP } from './map-access.js';

export const NAVIGATION_MAP = 'mapping-navigation';
export const WESTERN_STATES = Object.freeze([
  'az', 'ca', 'co', 'id', 'mt', 'nm',
  'nv', 'or', 'ut', 'wa', 'wy'
]);

const western = new Set(WESTERN_STATES);
const midwest = new Set(MIDWEST_STATES);
const sharedGroups = new Set(['roads', 'boundary']);
const regionalGroups = new Set([
  'parcels', 'claims', 'claimsBlmLands', 'surfaceManagement',
  'historicMines', 'withdrawals', 'withdrawalsAuthorized',
  'withdrawalsPending', 'plssTownships', 'plssSections',
  'plssGovernmentLots', 'plssSpecialSurveys', 'plssQuarterSections',
  'plssQuarterQuarterSections', 'plssSurveyPoints', 'plssIntersected',
  'plssSecondDivision'
]);

export function datasetAccessAllowed({ signedIn, entitlements, state, group }) {
  if (!signedIn || !Array.isArray(entitlements)) return false;
  const active = new Set(entitlements);
  if (group === 'roads' && state === 'western') return true;
  if (!western.has(state) && !midwest.has(state)) return false;
  if (sharedGroups.has(group)) return true;
  if (!regionalGroups.has(group)) return false;
  return western.has(state) || active.has(MIDWEST_MAP);
}

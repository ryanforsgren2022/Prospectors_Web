const regional = 'https://services5.arcgis.com/aEZWbbQHTw7fmHLY/arcgis/rest/services';
const listings = new Map([
  ['az', 'Arizona/19'], ['ca', 'California/25'], ['co', 'Colorado/16'],
  ['id', 'Idaho/7'], ['mt', 'Montana/22'], ['nm', 'NewMexico/10'],
  ['or', 'Oregon/13'], ['wa', 'Oregon/13'], ['ut', 'Utah/4'], ['wy', 'Wyoming/1']
]);

function listingUrl(state) {
  if (state === 'nv') {
    return 'https://services.arcgis.com/CXYUMoYknZtf5Qr3/arcgis/rest/services/ArcOnlineNvStateClaims/FeatureServer/1';
  }
  const entry = listings.get(state);
  if (!entry) return null;
  const [region, layer] = entry.split('/');
  return `${regional}/${region}MiningClaims/FeatureServer/${layer}`;
}

async function readListing(url, signal) {
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error('Claim listing unavailable');
  const data = await response.json();
  if (data.error || data.exceededTransferLimit) throw new Error('Incomplete claim listing');
  return data;
}

export default async function handler(req, res) {
  if (req.method !== 'GET') return res.status(405).end();
  const source = listingUrl(req.query.state);
  const raw = req.query.serials;
  if (!source || typeof raw !== 'string' || raw.length > 2200) {
    return res.status(400).json({ error: 'Invalid state or case numbers' });
  }
  const serials = [...new Set(raw.toUpperCase().split(','))];
  if (serials.length > 100 || serials.some(value => !/^[A-Z]{2,4}[0-9]{3,14}[A-Z0-9-]{0,6}$/.test(value))) {
    return res.status(400).json({ error: 'Invalid mining claim numbers' });
  }

  // Send only public case numbers to the listing, never the user's pin or account.
  const quoted = serials.map(serial => `'${serial}'`).join(',');
  const query = new URLSearchParams({
    where: `Serial_Number IN (${quoted}) OR Legacy_Serial_Number IN (${quoted})`,
    outFields: 'Serial_Number,Legacy_Serial_Number,Claimant',
    returnGeometry: 'false', f: 'json'
  });
  try {
    const signal = AbortSignal.timeout(8000);
    const [metadata, data] = await Promise.all([
      readListing(source + '?f=json', signal),
      readListing(source + '/query?' + query, signal)
    ]);
    const asOf = new Date(metadata.editingInfo.dataLastEditDate).toISOString().slice(0, 10);
    const names = new Map(serials.map(serial => [serial, new Set()]));
    for (const { attributes } of data.features) {
      const name = attributes.Claimant?.trim();
      if (!name) continue;
      for (const key of ['Serial_Number', 'Legacy_Serial_Number']) {
        const serial = attributes[key]?.toUpperCase().replace(/ /g, '');
        names.get(serial)?.add(name);
      }
    }
    const claims = Object.fromEntries(serials.map(serial => [
      serial, { names: [...names.get(serial)].sort(), asOf }
    ]));
    res.setHeader('Cache-Control', 'private, max-age=86400');
    return res.status(200).json({ source, claims });
  } catch {
    return res.status(502).json({ error: 'Claimant lookup unavailable' });
  }
}

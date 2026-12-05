export let currentListings = [];
export let neighborhoodDaily = [];
export let listingEvents = [];
export let publicMeta = null;

async function loadJson(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error(`Falha ao carregar ${path}: HTTP ${response.status}`);
  return response.json();
}

// Older daily exports counted the same unavailable listing again each day.
// The event file already records only available -> unavailable transitions.
function correctedRemovalCounts(daily, events) {
  const removals = new Map();
  for (const event of events) {
    if (event.type !== 'removed') continue;
    const key = JSON.stringify([event.date, event.city, event.neighborhood]);
    if (!removals.has(key)) removals.set(key, new Set());
    removals.get(key).add(event.id);
  }
  return daily.map(row => ({
    ...row,
    removed: removals.get(JSON.stringify([row.date, row.city, row.neighborhood]))?.size || 0
  }));
}

export async function loadPublicData() {
  const [current, daily, events, meta] = await Promise.all([
    loadJson('data/public/current.json'),
    loadJson('data/public/neighborhood_daily.json'),
    loadJson('data/public/listing_events.json'),
    loadJson('data/public/meta.json')
  ]);
  if (!Array.isArray(current) || !Array.isArray(daily) || !Array.isArray(events) || !meta || meta.schema_version !== 1) {
    throw new Error('Os arquivos públicos do mercado diário têm um formato inválido.');
  }
  currentListings = current;
  neighborhoodDaily = correctedRemovalCounts(daily, events);
  listingEvents = events;
  publicMeta = meta;
}

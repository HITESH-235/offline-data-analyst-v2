// Analysis needs an existing concrete catalog entry, never a whole database.
export function isAnalysisSource(id, catalog) {
  return typeof id === 'string' && id.length > 0 &&
    !/\.(db|sqlite)$/i.test(id) &&
    catalog.some(entry => entry.id === id);
}

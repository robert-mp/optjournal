/* Pure selection policy for the Market tab; market-view.js draws it.
 *
 * An empty facet Set filters nothing out, the defaults come from the payload, and
 * a selected day the filters hide heals to the first visible day from today on,
 * else to the latest visible day before it.
 */

export function seedFacets(chosen, defaults) {
  return chosen instanceof Set ? chosen : new Set(defaults);
}

export function eventPasses(event, countries, impacts) {
  return (countries.size === 0 || countries.has(event.country))
    && (impacts.size === 0 || impacts.has(event.impact));
}

export function facetsAtDefault(chosen, defaults) {
  return chosen.size === defaults.length && defaults.every((value) => chosen.has(value));
}

export function chooseMarketDay(visibleDays, today, selected) {
  if (selected && visibleDays.includes(selected)) return selected;
  const ahead = visibleDays.filter((day) => day >= today);
  if (ahead.length) return ahead[0];
  const behind = visibleDays.filter((day) => day < today);
  return behind.length ? behind[behind.length - 1] : null;
}

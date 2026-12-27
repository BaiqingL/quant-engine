import type { HlCoinTelemetry } from './types.js';
import { updateMarkup } from './html.js';

const legs = [
  ['Wick supply', 'v1013_c18n_o1'], ['Funding impulse', 'v1013_fb1c_o1'],
  ['Efficiency', 'v1013_kf48p_o1'], ['Funding spread', 'v1013_f_disp_o1'],
  ['Body chop', 'v1013_brcp_o1'], ['Premium gap', 'v1014_fp_ret_div_o1'],
  ['Participation', 'v1014_part18_o1'], ['Funding flips', 'v1014_f_flip72_o1'],
  ['Vol of vol', 'v1014_vov72_o1'], ['CLV acceleration', 'v1015_clv_acc12_48_o1'],
  ['Tail ratio', 'v1015_n_tail18_72_o1'], ['Return AC(1)', 'v1015_r_ac1_24_72_o1'],
  ['Trade AC(1)', 'v1015_n_nt_ac1_72_o1'], ['Premium impulse', 'v1015_n_p_imp12_72_o1'],
] as const;

export function legValues(coin?: HlCoinTelemetry) {
  return legs.map(([label, key], index) => {
    const n = coin?.[key];
    const value = typeof n === 'number' && Number.isFinite(n) ? n.toFixed(4) : '—';
    return { label, key, value, number: index + 1 };
  });
}

export function renderLegs(coins: HlCoinTelemetry[]): void {
  const select = document.getElementById('leg-coin') as HTMLSelectElement | null;
  const grid = document.getElementById('leg-grid');
  const count = document.getElementById('leg-count');
  if (!select || !grid || !count) return;
  if (coins.length !== select.length || coins.some((c, i) => select.options[i].value !== c.coin)) {
    const previous = select.value;
    select.replaceChildren(...coins.map(c => new Option(c.coin, c.coin)));
    if (coins.some(c => c.coin === previous)) select.value = previous;
  }
  select.disabled = !coins.length;
  select.onchange = () => renderLegs(coins);
  const rows = legValues(coins.find(c => c.coin === select.value));
  count.textContent = ' · ' + rows.filter(r => r.value !== '—').length + '/14 available';
  updateMarkup(grid, rows.map(r =>
    `<div title="${r.key}"><dt>L${r.number} · ${r.label}</dt><dd>${r.value}</dd></div>`
  ).join(''));
}

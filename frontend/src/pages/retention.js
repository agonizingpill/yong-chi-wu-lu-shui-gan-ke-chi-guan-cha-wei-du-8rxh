import {empty,headline,pill} from '../components/desk.js';
import {handle,inlineError} from '../form.js';
import {esc} from '../format.js';
import {actor,api} from '../store.js';
import {retentionStates} from '../types.js';

const rho = value => value === null ? '—' : value.toFixed(3);

function listChooser(name, items, findings, checked) {
  return `<fieldset><legend>${name}</legend>${items.map(item => {
    const row = findings?.items?.find(entry => entry.item_id === item.id);
    return `<label class="check"><input type="checkbox" name="${name}" value="${item.id}" ${checked(item) ? 'checked' : ''}>
      ${esc(item.code)} · ${esc(item.prompt)} ${item.pinned ? pill('固定保留') : ''}
      ${row?.strong ? pill(`因子 ${row.primary}`) : ''}</label>`;
  }).join('')}</fieldset>`;
}

function outcome(check, items) {
  if (check.state === 'failed') return `<p class="form-error">${esc(check.error || '验算未完成。')}</p>`;
  if (!check.results?.groups?.length) return empty('验算尚未开始。');
  const codes = ids => ids.map(id => items.find(item => item.id === id)?.code ?? id).join('、');
  return `<p><strong>${check.passed ? '通过' : '未通过'}</strong> · 留题 ${esc(codes(check.item_ids))}</p>
    <div class="load-table"><table><caption>每个教练组两个因子的斯皮尔曼相关（门槛 0.90）</caption>
    <thead><tr><th>教练组</th><th>样本</th><th>因子一</th><th>因子二</th><th>结论</th></tr></thead>
    <tbody>${check.results.groups.map(group => `<tr><th scope="row">${esc(group.code)}</th><td>${group.count}</td>
      ${group.spearman.map(row => `<td class="${row.passed ? 'positive' : 'negative'}">${rho(row.rho)} ${row.passed ? '' : pill('低于门槛')}</td>`).join('')}
      <td>${group.passed ? '通过' : '未通过'}</td></tr>`).join('')}</tbody></table></div>`;
}

function defaultKept(items, findings) {
  const keep = new Set(items.filter(item => item.pinned).map(item => item.id));
  for (const factor of [1, 2]) {
    const best = (findings?.items || [])
      .filter(row => row.primary === factor)
      .sort((a, b) => Math.abs(b.loadings[factor - 1]) - Math.abs(a.loadings[factor - 1]))[0];
    if (best) keep.add(best.item_id);
  }
  return keep;
}

export async function retentionPage(root,ctx) {
  const [reports,waves,forms,checks] = await Promise.all([api().reports(),api().waves(),api().forms(),api().retention()]);
  const approved = reports.filter(row => row.state === 'approved' && row.findings);
  const selected = approved.find(row => row.id === Number(ctx.query.get('id'))) || approved[0];
  const wave = waves.find(row => row.id === selected?.wave_id);
  const form = forms.find(row => row.id === wave?.form_id);
  const mine = checks.filter(row => row.report_id === selected?.id);
  const chosen = mine.find(row => row.id === Number(ctx.query.get('check'))) || mine[0];
  const canWrite = actor().role === 'supervisor' && selected;
  const items = form?.items || [];
  const suggested = selected ? defaultKept(items, selected.findings) : new Set();
  root.innerHTML = `${headline('留题验算','用核校时的模型给冻结答卷按整表和留题分别打分；每个教练组、每个因子的斯皮尔曼相关都达到 0.90 才算通过。')}
    <div class="analysis"><aside class="index">${approved.map(row => `<a href="#retention?id=${row.id}" ${row === selected ? 'aria-current="true"' : ''}>${esc(row.code)} ${pill(`${row.findings.count} 份`)}</a>`).join('') || empty('还没有已核校的报告。')}
      ${mine.length ? `<hr>${mine.map(row => `<a href="#retention?id=${selected.id}&check=${row.id}" ${row === chosen ? 'aria-current="true"' : ''}>${esc(row.code)} ${pill(retentionStates[row.state])} ${row.state === 'ready' ? pill(row.passed ? '通过' : '未通过') : ''}</a>`).join('')}` : ''}</aside>
    <section>${selected ? `<article class="pad">
      <div class="report-title"><h2>${esc(selected.code)}</h2>${pill(`种子 ${selected.findings.seed}`)}</div>
      <p>${esc(wave?.title)} · ${esc(form?.edition)} · 冻结 ${selected.findings.count} 份</p>
      ${chosen ? outcome(chosen, items) : empty('这张报告还没有留题验算。')}
      ${chosen?.passed ? `<p><a href="#editions?id=${form?.id}">到观察表版次按该名单签发新版</a></p>` : ''}
    </article>` : empty('先完成核校，再验算留题。')}
    ${canWrite ? `<form id="verify-form" class="pad"><h2>提交留题名单</h2>
      <p>两份名单可同时提交，各自单独验算；签发只认通过的原名单。</p>
      ${listChooser('list_a', items, selected.findings, id => suggested.has(id))}
      ${listChooser('list_b', items, selected.findings, () => false)}
      <button type="submit">开始验算</button>${inlineError}</form>` : ''}
    </section></div>`;
  handle(root.querySelector('#verify-form'),async formElement => {
    const data = new FormData(formElement);
    const lists = ['list_a','list_b'].map(name => data.getAll(name).map(Number)).filter(list => list.length);
    if (!lists.length) throw new Error('请至少勾选一份留题名单。');
    const queued = await api().verify({report_id:selected.id, lists});
    ctx.refresh(`${queued.map(row => row.code).join('、')} 已进入验算队列。`);
  });
}

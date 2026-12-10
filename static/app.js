const $ = (selector) => document.querySelector(selector);
let state = window.INITIAL_STATE;
let toastTimer;
let serverOffset = Date.parse(state.server_time) - Date.now();
let drawPending = false;
let removePending = false;
let previousFocus;

function escapeHtml(value) {
  const div = document.createElement('div');
  div.textContent = value;
  return div.innerHTML;
}

function showToast(message, type = 'ok') {
  const toast = $('#toast');
  toast.textContent = message;
  toast.className = `toast show ${type}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.className = 'toast'; }, 4000);
}

async function api(url, options = {}) {
  const response = await fetch(url, options);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(typeof payload.detail === 'string' ? payload.detail : payload.detail?.message || '请求失败，请检查输入后重试');
    error.detail = payload.detail;
    throw error;
  }
  return payload;
}

function render(next) {
  state = next;
  if (state.server_time) serverOffset = Date.parse(state.server_time) - Date.now();
  $('#remainingStat').textContent = state.remaining;
  $('#drawnStat').textContent = state.drawn;
  $('#poolCount').textContent = state.total;

  const chips = $('#participantList');
  chips.replaceChildren();
  if (!state.participants.length) {
    const empty = document.createElement('p');
    empty.className = 'empty';
    empty.textContent = '名单还是空的，快拉第一位选手入场！';
    chips.append(empty);
  }
  for (const person of state.participants) {
    const chip = document.createElement('span');
    chip.className = `chip ${person.draw_id ? 'drawn' : ''}`;
    const name = document.createElement('span');
    name.textContent = person.name;
    chip.append(name);
    if (person.draw_id) {
      const badge = document.createElement('i');
      badge.textContent = '已抽中';
      chip.append(badge);
    }
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'remove-participant';
    remove.textContent = '×';
    remove.setAttribute('aria-label', `移除 ${person.name}`);
    remove.title = `移除 ${person.name}`;
    remove.disabled = removePending;
    remove.addEventListener('click', () => removeParticipant(person));
    chip.append(remove);
    chips.append(chip);
  }

  const ranking = $('#rankingList');
  ranking.innerHTML = state.ranking.length
    ? state.ranking.map((entry, index) => `<li class="rank-${index + 1}"><span class="place">${String(index + 1).padStart(2, '0')}</span><span class="avatar">${escapeHtml(Array.from(entry.name)[0] || '')}</span><strong>${escapeHtml(entry.name)}</strong><span class="tag">${index === 0 ? '微波炉霸主' : `第 ${index + 1} 位加热`}</span></li>`).join('')
    : '<li class="rank-empty"><span>战报空空如也！</span><small>第一位幸运选手，即将登场！</small></li>';

  const button = $('#drawButton');
  let hint = '微波炉已经迫不及待了！';
  button.disabled = drawPending || removePending;
  button.querySelector('span').textContent = drawPending ? '命运洗牌中…' : '决定午饭命运';
  if (!state.is_open) {
    button.disabled = true;
    button.querySelector('span').textContent = '等待开战';
    hint = `每日 ${state.start}—${state.end} 开放抽签`;
  } else if (!state.total) {
    button.disabled = true;
    button.querySelector('span').textContent = '先添加参战选手';
    hint = '名单还是空的，先添加选手吧！';
  } else if (!state.remaining) {
    button.disabled = true;
    button.querySelector('span').textContent = '今日战斗结束';
    hint = '战斗结束，全员开饭！';
  }
  $('#drawHint').textContent = hint;
}

function showResult(winner) {
  previousFocus = document.activeElement;
  $('#winnerName').textContent = winner.name;
  $('#winnerRank').textContent = winner.rank;
  const modal = $('#resultModal');
  modal.hidden = false;
  requestAnimationFrame(() => modal.classList.add('open'));
  $('#closeModal').focus();
}

function closeResult() {
  const modal = $('#resultModal');
  modal.classList.remove('open');
  modal.hidden = true;
  if (previousFocus && !previousFocus.disabled) previousFocus.focus();
  else $('#name').focus();
}

async function removeParticipant(person) {
  if (removePending || drawPending) return;
  const rankingNote = person.draw_id ? '今天已公布的排名仍会保留。' : '今天将不再参与抽签。';
  if (!window.confirm(`确定长期移除「${person.name}」？${rankingNote}\n历史记录会保留，可以通过重新输入名字恢复。`)) return;
  removePending = true;
  render(state);
  try {
    const payload = await api(`/api/participants/${person.id}`, { method: 'DELETE' });
    render(payload.state);
    showToast(payload.message);
  } catch (error) {
    showToast(error.message, 'error');
    try { render(await api('/api/state')); } catch (_) { /* keep current state */ }
  } finally {
    removePending = false;
    render(state);
  }
}

$('#joinForm').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('button');
  const data = new FormData(form);
  button.disabled = true;
  button.textContent = '加入中…';
  try {
    const payload = await api('/api/participants', { method: 'POST', body: data });
    form.reset();
    render(payload.state);
    showToast(payload.message);
  } catch (error) { showToast(error.message, 'error'); }
  finally { button.disabled = false; button.textContent = '加入战局 →'; }
});

$('#drawButton').addEventListener('click', async () => {
  if (drawPending || removePending) return;
  drawPending = true;
  const button = $('#drawButton');
  button.disabled = true;
  button.classList.add('loading');
  button.querySelector('span').textContent = '命运洗牌中…';
  try {
    let payload;
    try {
      payload = await api('/api/draw', { method: 'POST' });
    } catch (error) {
      if (error.detail?.code !== 'ranking_constraint_conflict') throw error;
      if (!window.confirm(`${error.message}\n\n确定：仅本次放宽限制继续抽取。\n取消：返回，可先添加人员。`)) return;
      const form = new FormData();
      form.set('override_token', error.detail.override_token);
      payload = await api('/api/draw', { method: 'POST', body: form });
    }
    state = payload.state;
    showResult(payload.winner);
  } catch (error) {
    showToast(error.message, 'error');
    try { render(await api('/api/state')); } catch (_) { button.disabled = false; }
  } finally { drawPending = false; button.classList.remove('loading'); render(state); }
});

$('#closeModal').addEventListener('click', closeResult);
const resetTestRound = $('#resetTestRound');
if (resetTestRound) resetTestRound.addEventListener('click', async () => {
  if (!window.confirm('重开今天的测试？测试数据库中的今日排名将被清除，历史记录和正式数据库不受影响。')) return;
  resetTestRound.disabled = true;
  try {
    const payload = await api('/api/test/reset-today', { method: 'POST' });
    render(payload.state);
    showToast(payload.message);
  } catch (error) { showToast(error.message, 'error'); }
  finally { resetTestRound.disabled = false; }
});
$('.modal-backdrop').addEventListener('click', closeResult);
document.addEventListener('keydown', (event) => {
  if ($('#resultModal').hidden) return;
  if (event.key === 'Escape') closeResult();
  if (event.key === 'Tab') { event.preventDefault(); $('#closeModal').focus(); }
});

function updateClock() {
  const match = state.server_time.match(/([+-])(\d\d):(\d\d)$/);
  const minutes = match ? (match[1] === '+' ? 1 : -1) * (Number(match[2]) * 60 + Number(match[3])) : 0;
  const now = new Date(Date.now() + serverOffset + minutes * 60000);
  $('#timeStat').textContent = `${String(now.getUTCHours()).padStart(2, '0')}:${String(now.getUTCMinutes()).padStart(2, '0')}`;
}

render(state);
updateClock();
setInterval(updateClock, 1000);
setInterval(async () => {
  if (drawPending || removePending) return;
  try { const next = await api('/api/state'); if (!drawPending && !removePending) render(next); } catch (_) { /* keep current UI on transient errors */ }
}, 10000);

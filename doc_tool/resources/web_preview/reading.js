'use strict';
// 两个宿主仅在首次遇到图表时加载本地脚本，快速切章复用同一次加载。
let mermaidLoading;
window.loadReadingMermaid = url => {
  if (window.mermaid) return Promise.resolve(window.mermaid);
  if (!mermaidLoading) {
    mermaidLoading = new Promise(resolve => {
      const script = document.createElement('script');
      script.src = url;
      script.onload = () => resolve(window.mermaid);
      script.onerror = () => {
        script.remove();
        mermaidLoading = null;
        resolve(null);
      };
      document.head.append(script);
    });
  }
  return mermaidLoading;
};

window.createReadingRenderer = function(web = false) {
  const md = window.markdownit({
    html: false,        // 严格拦截正文中的任意活动 HTML（REQ-MD-05）
    xhtmlOut: false,
    breaks: false,      // CommonMark 规范：同一段落内连续行不拆为新段落
    langPrefix: 'language-',
    linkify: true,
    typographer: false
  });

  // markdown-it uses the blockquote terminators when scanning table rows.
  md.block.ruler.before('table', 'project_boundary', (state, line, end, silent) => {
    if (state.sCount[line] - state.blkIndent >= 4) return false;
    const raw = state.getLines(line, line + 1, state.blkIndent, false).trim();
    if (!/^(?:<!--(?:(?!-->).)*-->|<EMPTY_PAR\s*\/>)$/.test(raw)) return false;
    if (silent) return true;
    if (raw.startsWith('<EMPTY_PAR')) {
      state.push('empty_paragraph', '', 0).map = [line, line + 1];
    }
    if (/^<!--\s*TABLE:/.test(raw)) {
      const next = state.getLines(line + 1, Math.min(line + 10, end), state.blkIndent, false);
      if (!/^\s*<!--\s*TABLE_PROXY_BEGIN\s*-->\s*\|.*\n\s*\|\s*:?-/.test(next)) {
        state.push('external_table', '', 0).map = [line, line + 1];
      }
    }
    state.line = line + 1;
    return true;
  }, {alt:['paragraph','blockquote','list','reference']});
  md.renderer.rules.empty_paragraph = (tokens, i) =>
    '<span id="line-' + (tokens[i].map[0] + 1) + '" style="display: none;"></span>';
  md.renderer.rules.external_table = (tokens, i) => {
    const line = tokens[i].map[0] + 1;
    return '<p id="line-'+line+'" data-line-start="'+line+'" data-line-end="'+line+'">复杂表格，请查看 Word</p>';
  };
  md.inline.ruler.before('html_inline', 'project_inline', (state, silent) => {
    if (state.src[state.pos] !== '<') return false;
    const match = /^(?:<!--[^\n]*?-->|<br\s*\/?>)/i.exec(state.src.slice(state.pos));
    if (!match) return false;
    if (!silent && !match[0].startsWith('<!--')) state.push('hardbreak', 'br', 0);
    state.pos += match[0].length;
    return true;
  });

  // 1. 扩展任务列表语法（- [ ] 与 - [x]）（REQ-MD-01）
  md.core.ruler.after('inline', 'task-lists', function(state) {
    const tokens = state.tokens;
    for (let i = 2; i < tokens.length; i++) {
      if (tokens[i].type === 'inline' && tokens[i - 1].type === 'paragraph_open' && tokens[i - 2].type === 'list_item_open') {
        const text = tokens[i].content;
        if (/^\[[ xX]\][ 	]/.test(text)) {
          const checked = text[1] === 'x' || text[1] === 'X';
          tokens[i].content = text.slice(4);
          if (tokens[i].children && tokens[i].children.length > 0 && tokens[i].children[0].type === 'text') {
            tokens[i].children[0].content = tokens[i].children[0].content.replace(/^\[[ xX]\][ 	]/, '');
          }
          tokens[i - 2].attrJoin('class', 'task-list-item');
          const checkboxToken = new state.Token('html_inline', '', 0);
          checkboxToken.content = `<input type="checkbox" class="task-list-item-checkbox" ${checked ? 'checked' : ''} disabled /> `;
          tokens[i].children.unshift(checkboxToken);
        }
      }
    }
  });

  // 1.5. 项目扩展：预处理图片尺寸 =宽x高 与占位符 <EMPTY_PAR/>（REQ-MD-01、REQ-MD-04）
  function replaceOutsideInlineCode(str, regex, replacer) {
    const parts = str.split(/(`+[^`]*?`+)/g);
    for (let i = 0; i < parts.length; i += 2) {
      parts[i] = parts[i].replace(regex, replacer);
    }
    return parts.join('');
  }

  md.core.ruler.before('inline', 'doc_tool_fidelity_preprocess', function(state) {
    const imageRegexInside = /!\[([^\]]*)\]\(([^)\s]+)\s+=\s*(\d+)(?:x(\d+))?\)/g;
    const imageRegexOutside = /!\[([^\]]*)\]\(([^)\s]+)\)\s+=\s*(\d+)(?:x(\d+))?/g;
    for (let i = 0; i < state.tokens.length; i++) {
      const token = state.tokens[i];
      if (token.type === 'inline' && token.content.includes('![')) {
        let text = token.content;
        text = replaceOutsideInlineCode(text, imageRegexInside, function(m, alt, src, w, h) {
          return h ? `![${alt}](${src}){width=${w} height=${h}}` : `![${alt}](${src}){width=${w}}`;
        });
        text = replaceOutsideInlineCode(text, imageRegexOutside, function(m, alt, src, w, h) {
          return h ? `![${alt}](${src}){width=${w} height=${h}}` : `![${alt}](${src}){width=${w}}`;
        });
        token.content = text;
      }
    }
  });

  // 2. 注入行号锚点映射（REQ-MD-06）
  const defaultRender = (tokens, idx, options, env, self) => self.renderToken(tokens, idx, options);
  ['paragraph_open', 'heading_open', 'blockquote_open', 'bullet_list_open', 'ordered_list_open', 'list_item_open', 'tr_open', 'code_block'].forEach(type => {
    const orig = md.renderer.rules[type] || defaultRender;
    md.renderer.rules[type] = function(tokens, idx, options, env, self) {
      const token = tokens[idx];
      if (token.map && token.map.length >= 1) {
        const line = token.map[0] + 1;
        token.attrSet('data-line-start', String(line));
        token.attrSet('data-line-end', String(token.map[1]));
        if (type !== 'tr_open' || tokens[idx-1].type !== 'thead_open') token.attrSet('id', `line-${line}`);
        token.attrSet('data-line', String(line));
      }
      return orig(tokens, idx, options, env, self);
    };
  });

  // 3. 表格包裹层，保障宽表横向滚动阅读（REQ-MD-02）
  const origTableOpen = md.renderer.rules.table_open || defaultRender;
  md.renderer.rules.table_open = function(tokens, idx, options, env, self) {
    const token = tokens[idx];
    let lineAttr = '';
    if (token.map && token.map.length >= 1) {
      const line = token.map[0] + 1;
      lineAttr = ` id="line-${line}" data-line="${line}" data-line-start="${line}" data-line-end="${token.map[1]}"`;
    }
    return `<div class="table-wrapper"${lineAttr}>` + origTableOpen(tokens, idx, options, env, self);
  };
  const origTableClose = md.renderer.rules.table_close || defaultRender;
  md.renderer.rules.table_close = function(tokens, idx, options, env, self) {
    return origTableClose(tokens, idx, options, env, self) + '</div>';
  };

  // 4. 围栏代码块拦截 Mermaid 与普通代码保护（REQ-MD-01、REQ-MM-01）
  const origFence = md.renderer.rules.fence || defaultRender;
  md.renderer.rules.fence = function(tokens, idx, options, env, self) {
    const token = tokens[idx];
    const lang = (token.info || '').trim();
    const line = token.map && token.map.length >= 1 ? token.map[0] + 1 : 1;

    if (web) {
      const body = lang === 'mermaid' ? '<div class="mermaid">'+md.utils.escapeHtml(token.content)+'</div>' : origFence(tokens,idx,options,env,self);
      return '<div data-line-start="'+line+'" data-line-end="'+token.map[1]+'">'+body+'</div>';
    }
    if (lang === 'mermaid') {
      const rawCode = token.content;
      const escapedCode = rawCode.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
      return `
      <div class="mermaid-card" id="line-${line}" data-line="${line}" data-line-start="${line}" data-line-end="${token.map[1]}">
        <div class="mermaid-header">
          <span class="mermaid-header-title">Mermaid 图表</span>
          <div class="mermaid-header-actions">
            <button class="mermaid-btn btn-reset">100%</button>
            <button class="mermaid-btn btn-edit" title="在 Mermaid 工作台中编辑">编辑</button>
            <button class="mermaid-btn btn-view" title="放大并自由缩放探索">大图</button>
          </div>
        </div>
        <div class="mermaid-viewport" data-line="${line}" data-line-start="${line}" data-line-end="${token.map[1]}">
          <div class="mermaid-loading" style="color:var(--muted-text); font-size:12px;">正在绘制图表…</div>
        </div>
        <pre class="mermaid-raw" style="display:none;">${escapedCode}</pre>
      </div>`;
    }

    if (token.map && token.map.length >= 1) {
      token.attrSet('id', `line-${line}`);
      token.attrSet('data-line', String(line));
    }
    return '<div data-line-start="'+line+'" data-line-end="'+token.map[1]+'">' +
      origFence(tokens, idx, options, env, self) + '</div>';
  };

  // 5. 项目图片尺寸扩展处理（REQ-MD-04）
  function applyCustomImageSizes(html) {
    return html.replace(/<img\s+([^>]*?)src="([^"]+)"([^>]*?)>\{width=(\d+)(?:px)?(?:\s+height=(\d+)(?:px)?)?\}/g, function(match, p1, src, p2, w, h) {
      let style = `max-width: ${w}px; width: 100%;`;
      if (h) style += ` height: ${h}px;`;
      return `<img ${p1}src="${src}"${p2} style="${style}" width="${w}"${h ? ` height="${h}"` : ''}>`;
    });
  }

  // 6. 提示块处理（> [!NOTE]、> [!WARNING] 等）（REQ-MD-04）
  function applyAlertBlocks(html) {
    return html.replace(/<blockquote[^>]*>\s*<p([^>]*)>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s*<br>|\s+)((?:(?!<\/p>)[\s\S])*?)<\/p>\s*<\/blockquote>/gi, function(match, attrs, type, content) {
      const t = type.toUpperCase();
      const isWarn = t === 'WARNING' || t === 'CAUTION';
      const cls = isWarn ? 'alert-block alert-warn' : 'alert-block';
      return `<div class="${cls}"><div class="alert-title">${t}</div><p${attrs}>${content}</p></div>`;
    });
  }

  const render = md.render.bind(md);
  md.render = (text, env) => applyAlertBlocks(applyCustomImageSizes(render(text, env)));
  return md;
};

window.readingBlocks = root => Array.from(root.querySelectorAll(
  'li[data-line-start]:not(:has(p)),p[data-line-start],h1,h2,h3,h4,h5,h6,tr[data-line-start],.mermaid-card,pre[data-line-start],div[data-line-start]:not(.table-wrapper,.mermaid-viewport)'
)).filter(el => el.dataset.lineStart && !el.closest('[data-decoration]'));

window.readingQuote = el => {
  const copy = el.cloneNode(true);
  if (el.matches('li')) copy.querySelectorAll('ol,ul').forEach(list => list.remove());
  copy.querySelectorAll('[data-decoration],button,.block-comment-badge,.mermaid-header,.mermaid-viewport').forEach(e => e.remove());
  copy.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
  return (copy.cells ? Array.from(copy.cells, c => c.textContent.trim()).join(' | ') : copy.textContent).trim().slice(0, 240);
};

window.readingTarget = (root, line, blocks = readingBlocks(root)) => {
  if (line) return blocks.find(el => +el.dataset.lineStart === line) ||
    blocks.findLast(el => +el.dataset.lineStart <= line && +el.dataset.lineEnd >= line);
  const current = root.querySelector('[data-selected]');
  if (current && current.getBoundingClientRect().bottom > 0 && current.getBoundingClientRect().top < innerHeight) return current;
  return blocks.find(b => b.getBoundingClientRect().bottom > 80) || blocks.at(-1);
};

function markRange(el, [column, start, end, expected]) {
  const cell = column < 0 ? el : el.cells?.[column];
  if (!cell) return null;
  const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  const slices = [];
  let offset = 0, actual = '';
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (node.closest?.('[data-decoration]') || node.parentElement?.closest('[data-decoration]')) continue;
    if (node.nodeName === 'BR') offset++;
    if (node.nodeType !== Node.TEXT_NODE) continue;
    const chars = Array.from(node.data);
    const a = Math.max(0, start - offset), b = Math.min(chars.length, end - offset);
    if (a < b) {
      actual += chars.slice(a,b).join('');
      slices.push([node, chars.slice(0,a).join('').length, chars.slice(a,b).join('').length]);
    }
    offset += chars.length;
  }
  if (!slices.length || (expected && actual !== expected)) return null;
  let first;
  for (const [node, pos, width] of slices) {
    const text = node.splitText(pos);
    text.splitText(width);
    const mark = document.createElement('mark');
    mark.className = 'reading-insert';
    text.replaceWith(mark);
    mark.append(text);
    first ||= mark;
  }
  return first;
}

// 跳转只更新选中位置，保留展开的原文、表格滚动位置和批注控件。
const changeTargets = new WeakMap();
window.selectReadingChange = (root, active, scroll) => {
  root.querySelector('[data-selected]')?.removeAttribute('data-selected');
  const hit = changeTargets.get(root)?.[active];
  if (!hit) return;
  if (!hit.deleted) hit.el.dataset.selected = 'true';
  if (scroll) hit.target.scrollIntoView({block:'center', inline:'nearest'});
};

window.paintChanges = (root, changes, active = -1, scroll = false, blocks = readingBlocks(root)) => {
  root.querySelectorAll('[data-decoration="change"]').forEach(n => n.remove());
  root.querySelectorAll('.reading-insert').forEach(n => {
    const parent = n.parentNode;
    n.replaceWith(...n.childNodes);
    parent?.normalize();
  });
  root.querySelectorAll('.reading-block-change').forEach(n => n.classList.remove('reading-block-change'));
  const targets = [];
  changeTargets.set(root, targets);
  const byLine = new Map();
  for (const el of blocks) {
    const line = +el.dataset.lineStart;
    if (!byLine.has(line)) byLine.set(line, el);
  }
  changes.forEach((item, index) => {
    const el = byLine.get(item.line) || readingTarget(root, item.line, blocks) ||
      blocks.find(b => +b.dataset.lineStart > item.line) || blocks.at(-1) || root;
    const deleted = item.kind === '删除';
    const anchor = el.closest('.table-wrapper') || el;
    const wholeTable = item.kind.includes('表格') && !item.kind.includes('行') && anchor !== el;
    const host = el.cells ? el.cells[el.cells.length-1] : el;
    const tags = (item.spans || []).map(span => markRange(el, span));
    const exact = tags.length && tags.every(Boolean);
    const note = document.createElement('span');
    note.dataset.decoration = 'change';
    note.className = 'change-label';
    note.textContent = deleted ? '已删除一段' : item.kind === '表格行改写' ? '改写' : item.kind;
    note.title = item.kind;
    if (item.old) {
      if (exact && item.oldPart && item.oldPart.length <= 18 && tags.length === 1) {
        const del = document.createElement('del');
        del.dataset.decoration = 'change';
        del.textContent = item.oldPart;
        tags[0].before(del);
      } else {
        const button = document.createElement('button');
        button.textContent = '看原文';
        const old = document.createElement('span');
        old.className = 'reading-original';
        old.hidden = true;
        old.textContent = item.old;
        button.onclick = () => {
          old.hidden = !old.hidden;
          button.textContent = old.hidden ? '看原文' : '收起原文';
        };
        note.append(button, old);
      }
    }
    if (wholeTable) {
      anchor.before(note);
      anchor.classList.add('reading-block-change');
    } else if (deleted && anchor !== root) item.after ? anchor.after(note) : anchor.before(note);
    else {
      if (!exact && !deleted) el.classList.add('reading-block-change');
      host.append(note);
    }
    targets[index] = {el, deleted, target: deleted || wholeTable ? note : tags[0] || el};
  });
  selectReadingChange(root, active, scroll);
};

window.attachReading = (root, onComment, blocks = readingBlocks(root)) => {
  if (!onComment) root.querySelectorAll('[data-decoration="add"]').forEach(n => n.remove());
  for (const el of blocks) {
    el.classList.add('reading-anchor');
    el.onclick = event => {
      if (event.target.closest('button,a,[data-decoration]') ||
          event.target.closest('.reading-anchor') !== el) return;
      root.querySelector('[data-selected]')?.removeAttribute('data-selected');
      el.dataset.selected = 'true';
    };
    if (!onComment || el.querySelector(':scope > [data-decoration="add"], :scope > :is(td,th) > [data-decoration="add"]')) continue;
    const btn = document.createElement('button');
    btn.dataset.decoration = 'add';
    btn.className = 'reading-add';
    btn.title = '在此处批注';
    btn.setAttribute('aria-label', '在第 ' + el.dataset.lineStart + ' 行批注');
    btn.textContent = '＋';
    btn.onclick = ev => {ev.stopPropagation(); onComment(el);};
    (el.cells?.[0] || el).prepend(btn);
  }
};

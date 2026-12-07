// Port of Chatto's mention extraction (chatto/cli/internal/core/mentions.go scanMentions + mention_urls.go).
// shortcut: a small line-based Markdown scanner, not goldmark. Lists/blockquotes are not nested, fences and indented code
// inside list items are not recognised, a `www.` URL is not checked against the TLD list, and emphasis ignores the rule of 3. Upgrade if the corpus grows.
const MASK = '\0';
const alnum = (ch: string | undefined) => ch !== undefined && /[A-Za-z0-9]/.test(ch);
const handleChar = (ch: string | undefined) => alnum(ch) || ch === '_' || ch === '-';
const space = (ch: string) => /\s/.test(ch);
const punct = (ch: string) => ch === MASK || /[\p{P}\p{S}]/u.test(ch);

export function extractMentions(body: string): string[] {
  if (!body.includes('@')) return [];
  const c = body.split('');
  const mask = (a: number, b: number) => { for (let i = a; i < b; i++) c[i] = MASK; };
  const autolink = /<[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\s<>]*>/y;

  // Inline pass over one paragraph [a, b): mask code spans, links, images, autolinks and matched emphasis delimiters.
  function inline(a: number, b: number): void {
    const open: { ch: string; s: number; e: number }[] = [];
    for (let i = a; i < b;) {
      const ch = c[i]!;
      if (ch === '`') {
        let j = i;
        while (j < b && c[j] === '`') j++;
        let end = -1;
        for (let k = j; k < b && end < 0;) {
          if (c[k] !== '`') { k++; continue; }
          let m = k;
          while (m < b && c[m] === '`') m++;
          if (m - k === j - i) end = m; else k = m;
        }
        if (end < 0) i = j; else { mask(i, end); i = end; }
      } else if (ch === '[') {
        let depth = 0, close = -1;
        for (let k = i; k < b && close < 0; k++) { if (c[k] === '[') depth++; else if (c[k] === ']' && --depth === 0) close = k; }
        let end = -1;
        if (close >= 0 && c[close + 1] === '(') {
          depth = 0;
          for (let k = close + 1; k < b && end < 0; k++) { if (c[k] === '(') depth++; else if (c[k] === ')' && --depth === 0) end = k + 1; }
        }
        if (end < 0) i++; else { mask(i, end); i = end; }
      } else if (ch === '<') {
        autolink.lastIndex = i;
        const m = autolink.exec(body);
        if (m && i + m[0].length <= b) { mask(i, i + m[0].length); i += m[0].length; } else i++;
      } else if (ch === '*' || ch === '_') {
        let j = i;
        while (j < b && c[j] === ch) j++;
        const prev = i > a ? c[i - 1]! : ' ', next = j < b ? c[j]! : ' ';
        const left = !space(next) && (!punct(next) || space(prev) || punct(prev));
        const right = !space(prev) && (!punct(prev) || space(next) || punct(next));
        const canOpen = ch === '*' ? left : left && (!right || punct(prev));
        const canClose = ch === '*' ? right : right && (!left || punct(next));
        const opener = canClose ? open.map((o) => o.ch).lastIndexOf(ch) : -1;
        if (opener >= 0) { const o = open[opener]!; mask(o.s, o.e); mask(i, j); open.length = opener; }
        else if (canOpen) open.push({ ch, s: i, e: j });
        i = j;
      } else i++;
    }
  }

  // Block pass: mask fenced/indented code and blockquotes, strip heading/list markers, run inline() per paragraph.
  let pos = 0, para = -1, fence = '', quote = false;
  const flush = (end: number) => { if (para >= 0) inline(para, end); para = -1; };
  for (const line of body.split('\n')) {
    const start = pos, end = pos + line.length;
    pos = end + 1;
    const blank = !line.trim();
    if (fence) {
      mask(start, end);
      const t = line.trim();
      if (t.length >= fence.length && t.split(fence[0]!).join('') === '') fence = '';
      continue;
    }
    const open = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    const heading = /^( {0,3})#{1,6}(?=\s|$)/.exec(line);
    const item = /^( {0,3})([-+*]|\d{1,9}[.)])(?=\s)/.exec(line);
    if (quote && (blank || open || heading || item)) quote = false;
    if (quote) { mask(start, end); continue; }
    if (blank) { flush(start - 1); continue; }
    if (open) { flush(start - 1); fence = open[1]!; mask(start, end); continue; }
    if (/^ {0,3}>/.test(line)) { flush(start - 1); quote = true; mask(start, end); continue; }
    if (para < 0 && /^( {4}|\t)/.test(line)) { mask(start, end); continue; }
    if (heading) { flush(start - 1); mask(start, start + heading[0].length); inline(start, end); continue; }
    if (item) { flush(start - 1); mask(start, start + item[0].length); }
    if (para < 0) para = start;
  }
  flush(body.length);

  const urls = [...body.matchAll(/(?:https?:\/\/|www\.)[^\s<>)]*/gi)]
    .filter((m) => !/^www\./i.test(m[0]) || !(alnum(body[m.index - 1]) || '.:/-_@'.includes(body[m.index - 1] ?? ' ')))
    .map((m) => [m.index, m.index + m[0].length] as const);
  const found: string[] = [];
  for (let at = 0; at < c.length; at++) {
    if (c[at] !== '@' || alnum(c[at - 1])) continue;
    let end = at + 1;
    while (handleChar(c[end])) end++;
    if (end === at + 1) continue;
    while (c[end] === '.' && handleChar(c[end + 1])) { end += 2; while (handleChar(c[end])) end++; }
    const handle = c.slice(at + 1, end).join('');
    if (!urls.some(([s, e]) => at >= s && at < e) && !found.includes(handle)) found.push(handle);
    at = end - 1;
  }
  return found;
}

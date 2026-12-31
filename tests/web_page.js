// Runs the page's script against a stand-in DOM and prints what is on screen after each step.
const source = require('fs').readFileSync(0, 'utf8');
const scenario = JSON.parse(process.argv[2]);
function node(tag) {
  return {tag, children: [], value: '', hidden: false, own: '',
    set textContent(v) { this.own = v; this.children = []; },
    get textContent() { return this.own + this.children.map(c => c.textContent).join('\n'); },
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.own = ''; this.children = items; },
    scrollIntoView() {}};
}
const byId = {}, replies = [];
let ready;
global.window = {addEventListener() {}};
global.document = {createElement: node, getElementById: id => byId[id] ||= node(id),
  addEventListener(name, fn) { if (name === 'DOMContentLoaded') ready = fn; }};
global.localStorage = {setItem() {}};
global.fetch = async path => {
  const [status, body] = path === '/api/session' ? [200, {session_id: 's'}] : replies.shift();
  return {ok: status < 400, status, headers: {get: () => null}, json: async () => body};
};
new Function(source)();
const screen = () => ({results: document.getElementById('results').textContent,
  source: document.getElementById('source').textContent,
  message: document.getElementById('message').textContent});
(async () => {
  ready();
  const seen = [];
  for (const step of scenario) {
    replies.push(...step.replies);
    if (step.do === 'open') await document.getElementById('results').children[0].children.at(-1).onclick();
    else await document.getElementById(step.do + '-form').onsubmit({preventDefault() {}});
    seen.push(screen());
  }
  console.log(JSON.stringify(seen));
})();

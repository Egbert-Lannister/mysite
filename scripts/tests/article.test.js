const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../static/js/article.js'), 'utf8');
function run(render, dom = {}, browser = {}) {
  const sections = ['overview', 'method', 'experiments', 'conclusion'].map(id => ({id}));
  const toc = {id: 'contents'};
  const document = {
    readyState: 'complete',
    querySelector: selector => selector === '.article-content' ? sections[0] : null,
    querySelectorAll: selector => selector === '.article-content, [data-toc-link]' ? [...sections, toc] : [],
    getElementById: () => null,
    addEventListener: () => {},
    ...dom,
  };
  vm.runInNewContext(source, {document, window: {renderMathInElement: render, ...browser}});
}
test('renders dollar and backslash math in every research section and the contents', () => {
  const rendered = [];
  let options;
  run((section, opts) => { rendered.push(section.id); options = opts; });
  assert.deepEqual(rendered, ['overview', 'method', 'experiments', 'conclusion', 'contents']);
  assert.deepEqual(Array.from(options.delimiters, d => [d.left, d.right, d.display]), [
    ['$$', '$$', true], ['\\[', '\\]', true], ['\\(', '\\)', false], ['$', '$', false],
  ]);
});
test('an invalid formula in one section does not block later sections', () => {
  const rendered = [];
  run(section => {
    if (section.id === 'method') throw new Error('Invalid formula');
    rendered.push(section.id);
  });
  assert.deepEqual(rendered, ['overview', 'experiments', 'conclusion', 'contents']);
});
test('missing math library leaves raw content usable', () => {
  assert.doesNotThrow(() => run(undefined));
});

test('reading progress reaches 100% when the final line enters the viewport', () => {
  const progress = {style: {}, closest: () => ({offsetHeight: 60})};
  let top = 60;
  const article = {getBoundingClientRect: () => ({height: 1740, top, bottom: top + 1740})};
  const events = {};
  run(undefined, {
    getElementById: id => id === 'reading-progress' ? progress : null,
    querySelector: selector => selector.includes('.article-page') ? article : null,
  }, {
    innerHeight: 800, requestAnimationFrame: fn => fn(),
    addEventListener: (name, handler) => { events[name] = handler; },
  });
  assert.equal(progress.style.transform, 'scaleX(0.0000)');
  top -= 500;
  events.scroll();
  assert.equal(progress.style.transform, 'scaleX(0.5000)');
  top -= 500;
  events.scroll();
  assert.equal(progress.style.transform, 'scaleX(1.0000)');
});

test('image zoom preserves navigation links and explicit downloads', () => {
  const zoom = [];
  const images = [null, '/notes/', '/photo.webp', '/download.png'].map(pathname => ({
    closest: selector => selector === 'a[href]' && pathname
      ? {pathname, hasAttribute: name => name === 'download' && pathname === '/download.png'} : null,
    classList: {add() {}},
    addEventListener: type => { if (type === 'click') zoom.push(pathname); },
  }));
  run(undefined, {querySelectorAll: selector => selector.includes('.article-content img') ? images : []});
  assert.deepEqual(zoom, [null, '/photo.webp']);
});

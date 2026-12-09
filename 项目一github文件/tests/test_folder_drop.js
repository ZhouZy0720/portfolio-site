// 用模拟的浏览器目录项验证拖入文件夹的递归、分批读取和相对路径。
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../code_counter/static/app.js"), "utf8");
const begin = source.indexOf("function directoryEntries(");
const end = source.indexOf("function setBusy(", begin);
assert(begin >= 0 && end > begin);

const selected = new Map();
const messages = [];
const context = vm.createContext({
  selected, maxFiles: 10000, maxBytes: 512 * 1024 * 1024, maxSizeLabel: "512 MiB",
  busy: false, dropPending: false,
  refreshQueue() {}, toast(message) { messages.push(message); },
  addFiles() { throw new Error("不应退化成普通文件列表"); },
});
vm.runInContext(source.slice(begin, end) + "\nthis.addDroppedItems = addDroppedItems;", context);

function file(name) {
  return { name, isFile: true, file(resolve) { resolve({ name, size: 3 }); } };
}
function directory(name, batches) {
  return {
    name, isDirectory: true,
    createReader() {
      let index = 0;
      return { readEntries(resolve) { resolve(batches[index++] || []); } };
    },
  };
}
function item(entry) { return { webkitGetAsEntry() { return entry; } }; }

(async () => {
  const root = directory("project", [
    [file("main.py"), directory("src", [[file("a.js")], [file("b.py")], []])],
    [file("README.md")], []
  ]);
  await context.addDroppedItems([item(root)], []);
  assert.deepEqual([...selected.keys()], [
    "project/main.py", "project/src/a.js", "project/src/b.py", "project/README.md"
  ]);
  assert.equal(context.dropPending, false);

  await context.addDroppedItems([item(root)], []);
  assert.equal(selected.size, 4);
  assert(messages.some((message) => message.includes("路径重复")));
  console.log("文件夹拖入递归与路径测试通过");
})().catch((error) => { console.error(error); process.exitCode = 1; });

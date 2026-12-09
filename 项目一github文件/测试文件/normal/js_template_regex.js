// 独立的 JavaScript 注释
const url = "https://example.com/a//b";
const re = /ab\/cd/;

const message = `模板字符串中的 // 和 /* */ 不算注释`;
console.log(re.test("ab/cd"), url, message);

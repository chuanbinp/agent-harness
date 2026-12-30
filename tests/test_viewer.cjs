const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");

test("bridge authenticates, accepts only dashboard URLs, and disposes cleanly", async (t) => {
  const variables = new Map();
  const environment = {
    replace: (key, value) => variables.set(key, value),
    clear: () => variables.clear(),
  };
  const opened = [];
  let unavailable = false;
  const vscode = { commands: { executeCommand: async (...args) => {
    if (unavailable) throw new Error("Unsupported editor");
    opened.push(args);
  } } };
  const module = { exports: {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../browser/vscode/extension.js"), "utf8"), {
    exports: module.exports, URL,
    require: (name) => name === "vscode" ? vscode : require(name),
  });
  const context = { environmentVariableCollection: environment, subscriptions: [] };
  await module.exports.activate(context);
  t.after(() => context.subscriptions.forEach((item) => item.dispose()));
  const { port, token } = JSON.parse(variables.get("HARNESS_BROWSER_BRIDGE"));
  assert.equal(environment.persistent, false);
  async function request(body, authorization = `Bearer ${token}`, method = "POST") {
    return new Promise((resolve, reject) => {
      const req = http.request({ hostname: "127.0.0.1", port, path: "/", method,
        headers: { Authorization: authorization } }, (res) => {
        res.resume();
        res.on("end", () => resolve(res.statusCode));
      });
      req.on("error", reject);
      req.end(body);
    });
  }
  assert.equal(await request('{"url":"http://127.0.0.1:49152"}', "wrong-token"), 403);
  assert.equal(await request("", undefined, "GET"), 404);
  for (const url of ["https://example.com", "http://127.0.0.1:65536", "http://localhost:49152",
                     "http://127.0.0.1:49152/path", "file:///etc/passwd", "http://127.0.0.1:49152/?url=evil"]) {
    assert.equal(await request(JSON.stringify({ url })), 400, url);
  }
  assert.equal(await request("not JSON"), 400);
  assert.equal(opened.length, 0);
  assert.equal(await request('{"url":"http://127.0.0.1:49152"}'), 204);
  assert.equal(opened.length, 1);
  assert.deepEqual(opened[0], ["workbench.action.browser.open", "http://127.0.0.1:49152"]);
  unavailable = true;
  assert.equal(await request('{"url":"http://127.0.0.1:49152"}'), 503);
  context.subscriptions.forEach((item) => item.dispose());
  context.subscriptions.length = 0;
  assert.equal(variables.size, 0);
});

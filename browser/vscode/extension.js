const vscode = require("vscode");
const http = require("node:http");
const { randomBytes } = require("node:crypto");

exports.activate = async (context) => {
  const token = randomBytes(24).toString("hex");
  const server = http.createServer((request, response) => {
    if (request.headers.authorization !== `Bearer ${token}`) {
      response.writeHead(403).end();
      return;
    }
    if (request.method !== "POST" || request.url !== "/") {
      response.writeHead(404).end();
      return;
    }
    let body = "";
    request.setEncoding("utf8");
    request.on("data", (chunk) => {
      body += chunk;
      if (body.length > 1024) request.destroy();
    });
    request.on("error", () => {});
    request.on("end", async () => {
      let url;
      try {
        url = JSON.parse(body).url;
        if (typeof url !== "string" || !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}\/?$/.test(url)) {
          throw new Error("Expected a localhost dashboard URL");
        }
        new URL(url); // Also reject ports above 65535.
      } catch {
        response.writeHead(400).end();
        return;
      }
      try {
        await vscode.commands.executeCommand("workbench.action.browser.open", url);
        response.writeHead(204).end();
      } catch {
        response.writeHead(503).end();
      }
    });
  });
  server.requestTimeout = 3000;
  server.headersTimeout = 3000;
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const environment = context.environmentVariableCollection;
  environment.persistent = false;
  environment.description = "Open harness dashboards in this VS Code window";
  environment.replace("HARNESS_BROWSER_BRIDGE", JSON.stringify({ port: server.address().port, token }));
  context.subscriptions.push({ dispose() {
    environment.clear();
    server.close();
    server.closeAllConnections();
  } });
};

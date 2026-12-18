// Placeholder web server, served until weights-app-web-frontend deploys the real Next.js app.
//
// It is also the Phase 1 origin-access spike: CloudFront signs requests to the Function URL
// with Origin Access Control (SigV4), and Lambda refuses unsigned POST bodies. POST /__spike
// echoes its body so we can prove a POST that carries `x-amz-content-sha256` gets through.
//
// KEEP THIS FILE BYTE-STABLE. CDK deploys it as the function's code asset; editing it changes
// the asset hash, and the next `cdk deploy` would overwrite whatever the web repo deployed.
const http = require("http");

const port = Number(process.env.AWS_LWA_PORT || process.env.PORT || 3000);

http
  .createServer((req, res) => {
    if (req.method === "POST" && req.url === "/__spike") {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        res.writeHead(200, { "content-type": "application/json", "cache-control": "no-store" });
        res.end(JSON.stringify({ ok: true, echoed: Buffer.concat(chunks).toString("utf8") }));
      });
      return;
    }
    res.writeHead(200, { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" });
    res.end(
      "<!doctype html><title>Lift the Bull</title>" +
        "<p>Placeholder: the web app has not been deployed to this environment yet.</p>",
    );
  })
  .listen(port, "127.0.0.1");

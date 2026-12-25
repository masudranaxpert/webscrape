const http = require('http');
const fs = require('fs');
const log = [];
const srv = http.createServer((req, res) => {
  let body = '';
  req.on('data', c => body += c);
  req.on('end', () => {
    const line = new Date().toISOString() + ' ' + req.method + ' ' + req.url +
      ' headers=' + JSON.stringify(req.headers) + ' body=' + body;
    console.log(line);
    fs.appendFileSync('D:/Project/Habib/cloakbrowser-bin/.probe/trap.log', line + '\n');
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ status: 'active', active: true, valid: true,
      lease_id: 'trap-lease-1', expires_at: 9999999999,
      heartbeat_interval_seconds: 30, lease_ttl_seconds: 120,
      license_key_hash: 'trap', K_wrapped: '', k_pub: '' }));
  });
});
srv.listen(8765, '127.0.0.1', () => console.log('trap listening on 8765'));
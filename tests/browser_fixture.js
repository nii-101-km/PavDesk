// Local CDP protocol fixture. No browser, external page or JS evaluation.
const http = require('http');
const { WebSocketServer } = require('ws');
const url = 'http://example.test/page?secret=q#fragment';
const server = http.createServer((req, res) => {
  if (req.url !== '/json/list') return res.writeHead(404).end();
  res.end(JSON.stringify([{id:'selected', type:'page', url,
    webSocketDebuggerUrl:'ws://127.0.0.1:' + server.address().port + '/page/selected'}]));
});
new WebSocketServer({server, path:'/page/selected'}).on('connection', socket => {
  const send = msg => socket.send(JSON.stringify(msg));
  socket.on('message', raw => {
    const {id, method, params} = JSON.parse(raw);
    if (method === 'Page.enable') {
      send({method:'Runtime.consoleAPICalled', params:{args:[{value:'Hello'}]}});
      send({method:'Runtime.exceptionThrown', params:{exceptionDetails:{url}}});
      send({method:'Network.requestWillBeSent', params:{requestId:'1',request:{url}}});
      send({method:'Network.loadingFailed', params:{requestId:'1'}});
      send({method:'Network.responseReceived', params:{response:{status:404,url}}});
    }
    if (method === 'Runtime.evaluate') {
      if (params.expression === 'timeout') return;
      if (params.expression !== 'document.title') throw Error('Unexpected expression');
      return send({id, result:{result:{type:'string',value:'Fixture'}}});
    }
    send({id,result:{}});
  });
});
server.listen(0, '127.0.0.1', () => console.log(server.address().port));

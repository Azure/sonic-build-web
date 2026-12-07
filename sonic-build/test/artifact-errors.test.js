const assert = require('node:assert/strict');
const http = require('node:http');
const test = require('node:test');
const utils = require('../routes/utils');

let upstreamUrl;
const utilsModule = require.cache[require.resolve('../routes/utils')];
const originalExports = utilsModule.exports;
// Exercise the real HTTP helper and application against a loopback Azure API.
utilsModule.exports = {
    request(method, url, options) {
        const upstreamPath = new URL(url).pathname.endsWith('/artifacts')
            ? '/artifacts' : '/builds';
        return utils.request(method, upstreamUrl + upstreamPath, options);
    }
};
let app;
try {
    app = require('../app');
} finally {
    utilsModule.exports = originalExports;
}

test('artifact upstream errors', async function(t) {
    t.mock.method(console, 'error', function() {});
    let status = 200;
    let disconnect = false;
    let builds = [{ id: 123 }];
    let artifactRequests = 0;
    const upstream = http.createServer(function(req, res) {
        if (disconnect) {
            req.socket.destroy();
            return;
        }
        res.statusCode = status;
        if (req.url === '/artifacts') {
            artifactRequests++;
            res.end(JSON.stringify({
                resource: { downloadUrl: 'https://example.invalid/artifact?format=zip' }
            }));
        } else {
            res.end(JSON.stringify({ value: builds }));
        }
    });
    const website = http.createServer(app);
    t.after(async function() {
        await Promise.all([upstream, website].map(function(server) {
            return new Promise(function(resolve, reject) {
                server.close(function(error) {
                    if (error) reject(error);
                    else resolve();
                });
            });
        }));
    });
    await new Promise(resolve => upstream.listen(0, '127.0.0.1', resolve));
    upstreamUrl = 'http://127.0.0.1:' + upstream.address().port;
    await new Promise(resolve => website.listen(0, '127.0.0.1', resolve));
    const websiteUrl = 'http://127.0.0.1:' + website.address().port;
    const artifactPath = '/api/sonic/artifacts?platform=vs&buildId=123';

    async function get(url) {
        const response = await fetch(websiteUrl + url, {
            redirect: 'manual',
            signal: AbortSignal.timeout(10000)
        });
        const body = await response.text();
        return { response, body };
    }

    for (const upstreamStatus of [404, 403, 503]) {
        await t.test('preserves upstream HTTP ' + upstreamStatus, async function() {
            status = upstreamStatus;
            await assert.rejects(utils.request('GET', upstreamUrl + '/artifacts'),
                error => error instanceof Error && error.status === upstreamStatus);
            const result = await get(artifactPath);
            assert.equal(result.response.status, upstreamStatus);
            assert.match(result.body, new RegExp('HTTP ' + upstreamStatus));
        });
    }

    await t.test('rejects unexpected non-error upstream statuses', async function() {
        status = 204;
        await assert.rejects(utils.request('GET', upstreamUrl + '/artifacts'),
            error => error instanceof Error && error.status === 502);
    });

    await t.test('returns 404 without requesting artifacts when no build matches', async function() {
        status = 200;
        builds = [];
        const previousRequests = artifactRequests;
        const result = await get('/api/sonic/artifacts?platform=vs&branchName=missing');
        assert.equal(result.response.status, 404);
        assert.match(result.body, /No successful build/);
        assert.equal(artifactRequests, previousRequests);
    });

    await t.test('keeps successful latest-build and target redirects unchanged', async function() {
        builds = [{ id: 123 }];
        const result = await get('/api/sonic/artifacts?platform=vs&branchName=master&target=target/image.bin');
        assert.equal(result.response.status, 302);
        assert.equal(result.response.headers.get('location'),
            'https://example.invalid/artifact?format=file&subPath=%2Ftarget%2Fimage.bin');
    });

    await t.test('returns 502 on a transport failure and serves subsequent requests', async function() {
        disconnect = true;
        await assert.rejects(utils.request('GET', upstreamUrl + '/artifacts'),
            error => error instanceof Error && error.status === 502);
        const failed = await get(artifactPath);
        assert.equal(failed.response.status, 502);
        disconnect = false;
        const recovered = await get(artifactPath);
        assert.equal(recovered.response.status, 302);
    });
});

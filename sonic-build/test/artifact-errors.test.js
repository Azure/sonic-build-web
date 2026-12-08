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
        const upstream = new URL(url);
        const upstreamPath = method === 'POST' ? '/metadata'
            : upstream.pathname.endsWith('/artifacts')
                ? (upstream.searchParams.has('artifactName') ? '/download' : '/artifacts')
                : '/builds';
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
    let artifactListRequests = 0;
    let artifactListStatus = 200;
    let artifactList = { value: [{ id: 456 }] };
    const providerName = 'ms.vss-build-web.run-artifacts-data-provider';
    let metadata = { dataProviders: { [providerName]: null } };
    const upstream = http.createServer(function(req, res) {
        if (disconnect) {
            req.socket.destroy();
            return;
        }
        res.statusCode = status;
        if (req.url === '/download') {
            artifactRequests++;
            res.end(JSON.stringify({
                resource: { downloadUrl: 'https://example.invalid/artifact?format=zip' }
            }));
        } else if (req.url === '/artifacts') {
            artifactListRequests++;
            res.statusCode = artifactListStatus;
            res.end(typeof artifactList === 'string' ? artifactList : JSON.stringify(artifactList));
        } else if (req.url === '/metadata') {
            res.end(typeof metadata === 'string' ? metadata : JSON.stringify(metadata));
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
            await assert.rejects(utils.request('GET', upstreamUrl + '/download'),
                error => error instanceof Error && error.status === upstreamStatus);
            const result = await get(artifactPath);
            assert.equal(result.response.status, upstreamStatus);
            assert.match(result.body, new RegExp('HTTP ' + upstreamStatus));
        });
    }

    await t.test('rejects unexpected non-error upstream statuses', async function() {
        status = 204;
        await assert.rejects(utils.request('GET', upstreamUrl + '/download'),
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
        await assert.rejects(utils.request('GET', upstreamUrl + '/download'),
            error => error instanceof Error && error.status === 502);
        const failed = await get(artifactPath);
        assert.equal(failed.response.status, 502);
        disconnect = false;
        const recovered = await get(artifactPath);
        assert.equal(recovered.response.status, 302);
    });

    const filesPath = '/ui/sonic/pipelines/142/builds/123/artifacts/456'
        + '?branchName=master&artifactName=sonic-buildimage.vs';

    await t.test('returns 404 for a null provider when the build is missing', async function() {
        artifactListStatus = 404;
        const result = await get(filesPath);
        assert.equal(result.response.status, 404);
    });

    await t.test('returns 404 for a null provider when the artifact is missing', async function() {
        artifactListStatus = 200;
        artifactList = { value: [] };
        const result = await get(filesPath);
        assert.equal(result.response.status, 404);
        assert.match(result.body, /artifact was not found/);
    });

    await t.test('returns 502 for unavailable metadata when the artifact exists', async function() {
        artifactList = { value: [{ id: 456 }] };
        const result = await get(filesPath);
        assert.equal(result.response.status, 502);
        assert.match(result.body, /file listing is unavailable/);
    });

    await t.test('does not disguise artifact-list authorization or service failures as missing artifacts', async function() {
        for (const upstreamStatus of [403, 503]) {
            artifactListStatus = upstreamStatus;
            const result = await get(filesPath);
            assert.equal(result.response.status, upstreamStatus);
        }
        artifactListStatus = 200;
    });

    await t.test('rejects malformed artifact metadata instead of returning an empty success', async function() {
        for (const response of [{}, { dataProviders: { [providerName]: { items: 'invalid' } } }, 'invalid JSON']) {
            metadata = response;
            const result = await get(filesPath);
            assert.equal(result.response.status, 502);
        }
        metadata = { dataProviders: { [providerName]: null } };
    });

    await t.test('does not infer absence from a malformed artifact list', async function() {
        for (const response of [{ value: null }, { value: [null] }, 'invalid JSON']) {
            artifactList = response;
            const result = await get(filesPath);
            assert.equal(result.response.status, 502);
        }
        artifactList = { value: [{ id: 456 }] };
    });

    await t.test('keeps valid empty and populated file lists without extra upstream requests', async function() {
        const previousRequests = artifactListRequests;
        metadata = { dataProviders: { [providerName]: { items: [] } } };
        const empty = await get(filesPath);
        assert.equal(empty.response.status, 200);
        metadata.dataProviders[providerName].items = [
            { name: '/target/image.bin', size: 1, type: 'file' }
        ];
        const populated = await get(filesPath);
        assert.equal(populated.response.status, 200);
        assert.match(populated.body, /target\/image\.bin/);
        assert.match(populated.body, /buildId=123.*target=target%2Fimage\.bin/);
        assert.equal(artifactListRequests, previousRequests);
    });
});

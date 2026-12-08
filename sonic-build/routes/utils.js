const createError = require('http-errors');
const request = require('request');

function _request_internal(options) {
    return new Promise((resolve, reject) => {
        request(options, (error, response, body) => {
            if (error) {
                console.error(error);
                return reject(createError(502, 'Unable to contact the upstream service.'));
            }
            if (response.statusCode != 200) {
                const status = response.statusCode >= 400 && response.statusCode <= 599
                    ? response.statusCode : 502;
                const upstreamError = createError(status,
                    'Upstream request returned HTTP ' + response.statusCode + '.');
                console.error(upstreamError.message);
                return reject(upstreamError);
            }
            resolve(body);
        });
    });
}

async function _request(method, url, options=null) {
    if (options == null){
        options = {}
    }
    options['url'] = url;
    options['method'] = method;

    return _request_internal(options);
}

module.exports = Object.freeze({
    request: _request,
});
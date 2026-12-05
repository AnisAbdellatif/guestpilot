//! HTTP plumbing shared by every endpoint: errors as JSON, query parsing, body parsing, replies.

use std::collections::HashMap;

use bytes::Bytes;
use desktop_kit::Error;
use http_body_util::Full;
use hyper::header::{HeaderName, HeaderValue, CONTENT_TYPE};
use hyper::{Method, Response, StatusCode};
use serde::de::DeserializeOwned;
use serde_json::{json, Value};

pub const MAX_BODY: usize = 16 << 20;

pub struct Req {
    pub method: Method,
    pub url: String,
    pub body: Bytes,
}

#[derive(Debug)]
pub struct ApiErr(pub u16, pub Value);
pub type Res<T = Value> = Result<T, ApiErr>;

impl ApiErr {
    pub fn msg(code: u16, m: impl ToString) -> ApiErr {
        ApiErr(code, json!({ "error": m.to_string() }))
    }
}

/// Callers that know better (token launch, UAC) map `Unsupported` themselves.
impl From<Error> for ApiErr {
    fn from(e: Error) -> ApiErr {
        match e {
            Error::Locked => ApiErr::msg(409, "session locked"),
            Error::NotFound(m) => ApiErr::msg(404, m),
            Error::Unsupported(m) => ApiErr::msg(422, m),
            Error::Os(m) => ApiErr::msg(500, m),
        }
    }
}

pub fn bad(m: impl ToString) -> ApiErr {
    ApiErr::msg(400, m)
}

pub fn fail(m: impl ToString) -> ApiErr {
    ApiErr::msg(500, m)
}

pub enum Reply {
    Json(Value),
    Png {
        data: Vec<u8>,
        headers: Vec<(&'static str, String)>,
    },
}

/// Splits `/path?a=1&b=2` into the path and its percent-decoded query pairs.
pub fn split_url(url: &str) -> (&str, HashMap<String, String>) {
    let (path, query) = url.split_once('?').unwrap_or((url, ""));
    let pairs = query
        .split('&')
        .filter_map(|kv| kv.split_once('='))
        .map(|(k, v)| (decode(k), decode(v)))
        .collect();
    (path, pairs)
}

/// `%XX` and `+` (space) as in a form-encoded query; bad escapes stay as typed.
fn decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        let hex = |j: usize| b.get(j).and_then(|&c| (c as char).to_digit(16));
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if hex(i + 1).is_some() && hex(i + 2).is_some() => {
                out.push((hex(i + 1).unwrap_or(0) * 16 + hex(i + 2).unwrap_or(0)) as u8);
                i += 2;
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// The request body as `T`; an empty body counts as `{}`.
pub fn body<T: DeserializeOwned>(req: &Req) -> Res<T> {
    let raw: &[u8] = if req.body.iter().all(u8::is_ascii_whitespace) {
        b"{}"
    } else {
        &req.body
    };
    serde_json::from_slice(raw).map_err(|e| bad(format!("bad JSON body: {e}")))
}

pub fn response(reply: Res<Reply>) -> Response<Full<Bytes>> {
    let (code, content_type, data, extra) = match reply {
        Ok(Reply::Json(v)) => (200, "application/json", v.to_string().into_bytes(), vec![]),
        Ok(Reply::Png { data, headers }) => (200, "image/png", data, headers),
        Err(ApiErr(code, v)) => (code, "application/json", v.to_string().into_bytes(), vec![]),
    };
    let mut resp = Response::new(Full::new(Bytes::from(data)));
    *resp.status_mut() = StatusCode::from_u16(code).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    resp.headers_mut()
        .insert(CONTENT_TYPE, HeaderValue::from_static(content_type));
    for (k, v) in &extra {
        if let (Ok(name), Ok(val)) = (
            HeaderName::from_bytes(k.as_bytes()),
            HeaderValue::from_str(v),
        ) {
            resp.headers_mut().append(name, val);
        }
    }
    resp
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_url_separates_path_and_query() {
        let (path, q) = split_url("/screenshot?hwnd=12&max_width=800");
        assert_eq!(path, "/screenshot");
        assert_eq!(q["hwnd"], "12");
        assert_eq!(q["max_width"], "800");
        let (path, q) = split_url("/info");
        assert_eq!((path, q.len()), ("/info", 0));
    }

    #[test]
    fn query_values_are_percent_decoded() {
        let (_, q) = split_url("/ps?user=NT+AUTHORITY%5CSYSTEM&name=%zz%4");
        assert_eq!(q["user"], "NT AUTHORITY\\SYSTEM");
        assert_eq!(q["name"], "%zz%4");
        assert_eq!(decode("%C3%A9"), "é");
    }

    #[test]
    fn kit_errors_map_to_statuses() {
        let code = |e: Error| ApiErr::from(e).0;
        assert_eq!(code(Error::Locked), 409);
        assert_eq!(code(Error::NotFound("x".into())), 404);
        assert_eq!(code(Error::Unsupported("x")), 422);
        assert_eq!(code(Error::Os("x".into())), 500);
    }

    #[test]
    fn errors_serialize_as_error_objects() {
        let e = ApiErr::msg(404, "nope");
        assert_eq!(
            (e.0, e.1.to_string()),
            (404, r#"{"error":"nope"}"#.to_string())
        );
    }
}

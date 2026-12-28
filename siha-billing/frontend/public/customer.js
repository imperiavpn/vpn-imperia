"use strict";

async function customerRequest(path, data) {
  const options = {cache:"no-store", credentials:"same-origin"};
  if (data) {
    const csrf = await fetch("/api/csrf", options);
    if (!csrf.ok) throw new Error();
    options.method = "POST";
    options.headers = {"Content-Type":"application/json","X-CSRF-Token":(await csrf.json()).token};
    options.body = JSON.stringify(data);
  }
  const result = await fetch("/api/v1/" + path, options);
  const value = await result.json();
  if (result.status === 401 && path === "profile") return null;
  if (!result.ok) throw new Error(value.error);
  return value;
}

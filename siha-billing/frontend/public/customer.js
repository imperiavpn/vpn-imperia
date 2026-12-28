"use strict";

function invitationFrom(query) {
  const ref = query.get("ref");
  return /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(ref) ? ref : null;
}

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

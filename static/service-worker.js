const CACHE_NAME = "electro-tech-static-v1";
const STATIC_ASSETS = [
    "/static/bootstrap/css/bootstrap.min.css",
    "/static/estilos.css",
    "/static/tienda.js",
    "/static/reservas.js",
    "/static/pwa.js",
    "/static/validador.js",
    "/static/bootstrap/js/bootstrap.bundle.min.js",
    "/static/icons/app-icon.svg",
    "/static/icons/app-icon-192.png",
    "/static/icons/app-icon-512.png",
];

self.addEventListener("install", (evento) => {
    evento.waitUntil(
        caches.open(CACHE_NAME)
            .then((cache) => cache.addAll(STATIC_ASSETS))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener("activate", (evento) => {
    evento.waitUntil(
        caches.keys()
            .then((nombres) => Promise.all(
                nombres
                    .filter((nombre) => nombre.startsWith("electro-tech-static-")
                        && nombre !== CACHE_NAME)
                    .map((nombre) => caches.delete(nombre))
            ))
            .then(() => self.clients.claim())
    );
});

self.addEventListener("fetch", (evento) => {
    const url = new URL(evento.request.url);
    if (
        evento.request.method !== "GET"
        || url.origin !== self.location.origin
        || !url.pathname.startsWith("/static/")
    ) {
        return;
    }
    evento.respondWith(
        caches.match(evento.request).then((respuesta) => (
            respuesta || fetch(evento.request)
        ))
    );
});

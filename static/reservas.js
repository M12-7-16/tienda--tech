(() => {
    const autenticado = document.body.dataset.autenticado === "true";
    const mensaje = document.getElementById("estado-reservas");
    const lista = document.getElementById("lista-reservas");
    let refrescandoVencidas = false;

    async function solicitar(ruta, opciones = {}) {
        const headers = new Headers(opciones.headers || {});
        if (opciones.body) {
            headers.set("Content-Type", "application/json");
        }
        const respuesta = await fetch(ruta, {
            ...opciones,
            headers,
            credentials: "same-origin",
        });
        if (respuesta.status === 204) {
            return null;
        }
        const tipo = respuesta.headers.get("content-type") || "";
        if (!tipo.includes("application/json")) {
            throw new Error(
                respuesta.ok
                    ? "El servidor devolvió una respuesta inesperada."
                    : `No fue posible completar la operación (${respuesta.status}).`
            );
        }
        const datos = await respuesta.json();
        if (!respuesta.ok) {
            if (respuesta.status === 401) {
                irAIniciarSesion();
            }
            throw new Error(datos.error || "No fue posible completar la operación.");
        }
        return datos;
    }

    function irAIniciarSesion() {
        const siguiente = `${window.location.pathname}${window.location.search}${window.location.hash}`;
        window.location.assign(
            `/iniciar-sesion?next=${encodeURIComponent(siguiente)}`
        );
    }

    function mostrarMensaje(texto, error = false) {
        if (!mensaje) {
            return;
        }
        mensaje.textContent = texto;
        mensaje.classList.toggle("message-error", error);
        mensaje.classList.toggle("message-success", !error);
    }

    function crearReserva(reserva) {
        const tarjeta = document.createElement("article");
        tarjeta.className = "reservation-card timer-safe";

        const encabezado = document.createElement("div");
        encabezado.className = "reservation-card-heading";
        const icono = document.createElement("span");
        icono.className = "reservation-product-icon";
        icono.setAttribute("aria-hidden", "true");
        icono.textContent = "ET";

        const producto = document.createElement("div");
        const nombre = document.createElement("h3");
        nombre.className = "reservation-product-name";
        nombre.textContent = reserva.producto;
        const cantidad = document.createElement("p");
        cantidad.className = "reservation-quantity";
        cantidad.textContent = `${reserva.cantidad} ${reserva.cantidad === 1 ? "unidad reservada" : "unidades reservadas"}`;
        producto.append(nombre, cantidad);
        encabezado.append(icono, producto);

        const tiempo = document.createElement("div");
        tiempo.className = "reservation-time";
        const etiqueta = document.createElement("span");
        etiqueta.textContent = "Tiempo restante";
        const contador = document.createElement("strong");
        contador.className = "reservation-countdown timer-safe";
        contador.dataset.vence = reserva.vence_en;
        contador.dataset.creada = reserva.creada_en;
        tiempo.append(etiqueta, contador);

        const acciones = document.createElement("div");
        acciones.className = "reservation-actions";
        const cancelar = document.createElement("button");
        cancelar.type = "button";
        cancelar.className = "btn btn-outline-danger";
        cancelar.textContent = "Cancelar reserva";
        cancelar.dataset.reservaId = reserva.id;
        cancelar.dataset.accion = "cancelar";
        acciones.append(cancelar);

        tarjeta.append(encabezado, tiempo, acciones);
        return tarjeta;
    }

    function actualizarContadores() {
        let hayVencida = false;
        for (const contador of document.querySelectorAll("[data-vence]")) {
            const vence = new Date(contador.dataset.vence).getTime();
            const creada = new Date(contador.dataset.creada).getTime();
            const restante = Math.max(0, vence - Date.now());
            const duracion = Math.max(1, vence - creada);
            const porcentaje = Math.max(0, Math.min(100, restante / duracion * 100));
            const minutos = Math.floor(restante / 60000);
            const segundos = Math.floor((restante % 60000) / 1000);
            contador.textContent = `${String(minutos).padStart(2, "0")}:${String(segundos).padStart(2, "0")}`;

            const nivel = restante <= 60000
                ? "timer-critical"
                : restante <= 120000
                    ? "timer-warning"
                    : "timer-safe";
            contador.classList.remove("timer-safe", "timer-warning", "timer-critical");
            contador.classList.add(nivel);
            const tarjeta = contador.closest(".reservation-card");
            if (tarjeta) {
                tarjeta.classList.remove(
                    "timer-safe",
                    "timer-warning",
                    "timer-critical"
                );
                tarjeta.classList.add(nivel);
                const barra = tarjeta.querySelector(".reservation-meter span");
                if (barra) {
                    barra.style.width = `${porcentaje}%`;
                }
            }
            hayVencida = hayVencida || restante === 0;
        }
        if (hayVencida && !refrescandoVencidas && lista) {
            refrescandoVencidas = true;
            cargarReservas()
                .then(() => mostrarMensaje("Una reserva venció y sus unidades volvieron al inventario."))
                .catch((error) => mostrarMensaje(error.message, true))
                .finally(() => {
                    refrescandoVencidas = false;
                });
        }
    }

    async function cargarReservas() {
        if (!lista) {
            return;
        }
        const reservas = await solicitar("/api/reservas");
        lista.replaceChildren();
        if (reservas.length === 0) {
            const vacia = document.createElement("div");
            vacia.className = "reservation-empty";
            const titulo = document.createElement("strong");
            titulo.textContent = "Aún no tienes reservas";
            const detalle = document.createElement("span");
            detalle.textContent = "Agrega un producto desde el catálogo para comenzar.";
            vacia.append(titulo, detalle);
            lista.append(vacia);
            return;
        }
        for (const reserva of reservas) {
            lista.append(crearReserva(reserva));
        }
        actualizarContadores();
    }

    async function actualizarDisponibilidad() {
        const productos = await solicitar("/api/productos");
        for (const producto of productos) {
            for (const celda of document.querySelectorAll(
                `[data-disponibles="${producto.id}"]`
            )) {
                celda.textContent = producto.disponibles;
            }
            const mensajeProducto = producto.disponibles < 1
                ? "Sin disponibilidad temporal"
                : producto.estado !== "Disponible"
                    ? "No disponible para reservar"
                    : "";
            for (const nota of document.querySelectorAll(
                `[data-mensaje-disponibilidad="${producto.id}"]`
            )) {
                nota.textContent = mensajeProducto;
            }
            for (const formulario of document.querySelectorAll(
                `[data-producto-id="${producto.id}"]`
            )) {
                const cantidad = formulario.elements.cantidad;
                const boton = formulario.querySelector("button");
                cantidad.max = producto.disponibles;
                if (Number(cantidad.value) > producto.disponibles) {
                    cantidad.value = Math.max(producto.disponibles, 1);
                }
                const noDisponible = producto.disponibles < 1
                    || producto.estado !== "Disponible";
                cantidad.disabled = noDisponible;
                boton.disabled = noDisponible;
            }
        }
    }

    document.addEventListener("submit", async (evento) => {
        const objetivo = evento.target;
        const formulario = objetivo instanceof Element
            ? objetivo.closest(".reservar-formulario")
            : null;
        if (!formulario) {
            return;
        }
        evento.preventDefault();
        if (!autenticado) {
            irAIniciarSesion();
            return;
        }
        const boton = formulario.querySelector("button");
        boton.disabled = true;
        try {
            await solicitar("/api/reservas", {
                method: "POST",
                body: JSON.stringify({
                    producto_id: formulario.dataset.productoId,
                    cantidad: Number(formulario.elements.cantidad.value),
                }),
            });
            mostrarMensaje("Producto reservado por 5 minutos.");
            if (lista) {
                await cargarReservas();
                await actualizarDisponibilidad();
            } else {
                window.location.assign("/carrito");
            }
        } catch (error) {
            mostrarMensaje(error.message, true);
            if (autenticado) {
                await actualizarDisponibilidad().catch((fallo) => {
                    mostrarMensaje(fallo.message, true);
                });
            }
        } finally {
            boton.disabled = false;
        }
    });

    if (lista && autenticado) {
        lista.addEventListener("click", async (evento) => {
            const objetivo = evento.target;
            const boton = objetivo instanceof Element
                ? objetivo.closest("button[data-accion='cancelar']")
                : null;
            if (!boton) {
                return;
            }
            boton.disabled = true;
            try {
                await solicitar(
                    `/api/reservas/${boton.dataset.reservaId}/cancelar`,
                    { method: "POST" }
                );
                mostrarMensaje("Reserva cancelada; las unidades están disponibles.");
                await cargarReservas();
                await actualizarDisponibilidad();
            } catch (error) {
                mostrarMensaje(error.message, true);
                boton.disabled = false;
            }
        });
    }

    if (autenticado && lista) {
        cargarReservas().catch((error) => mostrarMensaje(error.message, true));
    }
    actualizarDisponibilidad().catch((error) => {
        mostrarMensaje(error.message, true);
    });
    window.setInterval(actualizarContadores, 1000);
    window.setInterval(() => {
        actualizarDisponibilidad().catch((error) => {
            mostrarMensaje(error.message, true);
        });
    }, 5000);
})();

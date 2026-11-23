(() => {
    const mensaje = document.getElementById("estado-reservas");
    const lista = document.getElementById("lista-reservas");
    if (!mensaje || !lista) {
        return;
    }

    const claveFolio = "reserva_id";
    let reservaId = sessionStorage.getItem(claveFolio);
    let refrescandoVencidas = false;

    async function solicitar(ruta, opciones = {}) {
        const headers = new Headers(opciones.headers || {});
        if (opciones.body) {
            headers.set("Content-Type", "application/json");
        }
        if (reservaId) {
            headers.set("X-Reserva-Id", reservaId);
        }
        const respuesta = await fetch(ruta, { ...opciones, headers });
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
            throw new Error(datos.error || "No fue posible completar la operación.");
        }
        return datos;
    }

    function mostrarMensaje(texto, error = false) {
        mensaje.textContent = texto;
        mensaje.classList.toggle("message-error", error);
        mensaje.classList.toggle("message-success", !error);
    }

    function crearAccion(contenedor, texto, id, accion, clase) {
        const boton = document.createElement("button");
        boton.type = "button";
        boton.className = `btn ${clase}`;
        boton.textContent = texto;
        boton.dataset.reservaId = id;
        boton.dataset.accion = accion;
        contenedor.append(boton);
    }

    function actualizarContadores() {
        let hayVencida = false;
        for (const contador of document.querySelectorAll("[data-vence]")) {
            const tarjeta = contador.closest(".reservation-card");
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
            if (tarjeta) {
                tarjeta.classList.remove("timer-safe", "timer-warning", "timer-critical");
                tarjeta.classList.add(nivel);
                const barra = tarjeta.querySelector(".reservation-meter span");
                if (barra) {
                    barra.style.width = `${porcentaje}%`;
                }
                const medidor = tarjeta.querySelector(".reservation-meter");
                if (medidor) {
                    medidor.setAttribute("aria-valuenow", String(Math.round(porcentaje)));
                    medidor.setAttribute(
                        "aria-valuetext",
                        `${contador.textContent} restantes`
                    );
                }
            }
            hayVencida = hayVencida || restante === 0;
        }
        if (hayVencida && !refrescandoVencidas) {
            refrescandoVencidas = true;
            actualizarPanel()
                .then(() => mostrarMensaje("Una reserva venció y sus unidades volvieron al inventario."))
                .catch((error) => mostrarMensaje(error.message, true))
                .finally(() => {
                    refrescandoVencidas = false;
                });
        }
    }

    function crearReserva(reserva) {
        const tarjeta = document.createElement("article");
        tarjeta.className = "reservation-card timer-safe";

        const encabezado = document.createElement("div");
        encabezado.className = "reservation-card-heading";
        const insignia = document.createElement("span");
        insignia.className = "reservation-product-icon";
        insignia.setAttribute("aria-hidden", "true");
        insignia.textContent = "ET";
        const producto = document.createElement("div");
        const nombre = document.createElement("h3");
        nombre.className = "reservation-product-name";
        nombre.textContent = reserva.producto;
        const cantidad = document.createElement("p");
        cantidad.className = "reservation-quantity";
        cantidad.textContent = `${reserva.cantidad} ${reserva.cantidad === 1 ? "unidad reservada" : "unidades reservadas"}`;
        producto.append(nombre, cantidad);
        encabezado.append(insignia, producto);

        const tiempo = document.createElement("div");
        tiempo.className = "reservation-time";
        const etiqueta = document.createElement("span");
        etiqueta.textContent = "Tiempo restante";
        const contador = document.createElement("strong");
        contador.className = "reservation-countdown timer-safe";
        contador.dataset.vence = reserva.vence_en;
        contador.dataset.creada = reserva.creada_en;
        tiempo.append(etiqueta, contador);

        const meter = document.createElement("div");
        meter.className = "reservation-meter";
        meter.setAttribute("role", "progressbar");
        meter.setAttribute("aria-label", "Tiempo restante de la reserva");
        meter.setAttribute("aria-valuemin", "0");
        meter.setAttribute("aria-valuemax", "100");
        meter.setAttribute("aria-valuenow", "100");
        const progreso = document.createElement("span");
        meter.append(progreso);

        const acciones = document.createElement("div");
        acciones.className = "reservation-actions";
        crearAccion(
            acciones,
            "Confirmar pedido",
            reserva.id,
            "confirmar",
            "btn-primary"
        );
        crearAccion(
            acciones,
            "Cancelar reserva",
            reserva.id,
            "cancelar",
            "btn-outline-danger"
        );
        tarjeta.append(encabezado, tiempo, meter, acciones);
        return tarjeta;
    }

    async function cargarReservas() {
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

    async function actualizarPanel() {
        await cargarReservas();
        await actualizarDisponibilidad();
    }

    setInterval(actualizarContadores, 1000);
    setInterval(() => {
        actualizarDisponibilidad().catch((error) => {
            mostrarMensaje(error.message, true);
        });
    }, 5000);

    document.addEventListener("submit", async (evento) => {
        const objetivo = evento.target;
        const formulario = objetivo instanceof Element
            ? objetivo.closest(".reservar-formulario")
            : null;
        if (!formulario) {
            return;
        }
        evento.preventDefault();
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
            await actualizarPanel();
        } catch (error) {
            mostrarMensaje(error.message, true);
            await actualizarPanel();
        }
    });

    lista.addEventListener("click", async (evento) => {
        const objetivo = evento.target;
        const boton = objetivo instanceof Element
            ? objetivo.closest("button[data-accion]")
            : null;
        if (!boton) {
            return;
        }
        boton.disabled = true;
        try {
            const datos = await solicitar(
                `/api/reservas/${boton.dataset.reservaId}/${boton.dataset.accion}`,
                { method: "POST" }
            );
            if (boton.dataset.accion === "confirmar") {
                mostrarMensaje(`Pedido confirmado: folio ${datos.pedido_id}.`);
            } else {
                mostrarMensaje("Reserva cancelada; las unidades están disponibles.");
            }
            await actualizarPanel();
        } catch (error) {
            mostrarMensaje(error.message, true);
            await actualizarPanel();
        }
    });

    async function iniciar() {
        if (!reservaId) {
            const datos = await solicitar("/api/reservas/visitante", {
                method: "POST",
            });
            reservaId = datos.reserva_id;
            sessionStorage.setItem(claveFolio, reservaId);
        }
        await actualizarPanel();
        mostrarMensaje(
            "Tu folio de visitante está listo. Las reservas vencen en 5 minutos."
        );
    }

    iniciar().catch((error) => mostrarMensaje(error.message, true));
})();

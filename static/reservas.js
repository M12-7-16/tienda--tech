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
        const total = document.createElement("p");
        total.className = "reservation-total";
        total.textContent = `Total: ${reserva.moneda} ${reserva.total}`;
        producto.append(nombre, cantidad, total);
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
            "Pagar con PayPal (QR)",
            reserva.id,
            "pagar",
            "btn-primary"
        );
        crearAccion(
            acciones,
            "Cancelar reserva",
            reserva.id,
            "cancelar",
            "btn-outline-danger"
        );
        const pago = document.createElement("div");
        pago.className = "reservation-payment";
        pago.hidden = true;
        tarjeta.append(encabezado, tiempo, meter, acciones, pago);
        if (reserva.pago_pedido_id) {
            const botonPago = acciones.querySelector('[data-accion="pagar"]');
            botonPago.disabled = true;
            botonPago.textContent = "Pago en espera";
            cargarPago(reserva.pago_pedido_id, pago, botonPago);
        }
        return tarjeta;
    }

    function mostrarPago(panel, datos) {
        panel.replaceChildren();
        panel.hidden = false;
        panel.dataset.pedidoId = datos.pedido_id;
        const cancelar = panel.closest(".reservation-card").querySelector(
            '[data-accion="cancelar"]'
        );
        if (cancelar) {
            cancelar.disabled = true;
        }

        const total = document.createElement("strong");
        total.className = "reservation-payment-total";
        total.textContent = `Paga ${datos.moneda} ${datos.total}`;

        const imagen = document.createElement("img");
        imagen.className = "reservation-payment-qr";
        imagen.src = datos.qr_url;
        imagen.alt = "Código QR para pagar con PayPal";

        const instrucciones = document.createElement("p");
        instrucciones.textContent = "Escanea este código con tu teléfono para abrir PayPal y completar el pago.";

        const enlace = document.createElement("a");
        enlace.className = "reservation-payment-link";
        enlace.href = datos.aprobacion_url;
        enlace.target = "_blank";
        enlace.rel = "noopener noreferrer";
        enlace.textContent = "Abrir PayPal en este dispositivo";

        panel.append(total, imagen, instrucciones, enlace);
    }

    function mostrarVerificacionPago(panel, pago) {
        panel.replaceChildren();
        panel.hidden = false;
        panel.dataset.pedidoId = pago.pedido_id;
        const cancelar = panel.closest(".reservation-card").querySelector(
            '[data-accion="cancelar"]'
        );
        if (cancelar) {
            cancelar.disabled = true;
        }
        const estado = document.createElement("p");
        estado.textContent = "PayPal está confirmando el pago. Si tarda, puedes reintentar la verificación.";
        const enlace = document.createElement("a");
        enlace.className = "reservation-payment-link";
        enlace.href = pago.verificar_url;
        enlace.textContent = "Reintentar verificación";
        panel.append(estado, enlace);
    }

    async function vigilarPago(pedidoId, panel, boton) {
        if (panel.dataset.pedidoId !== pedidoId) {
            return;
        }
        try {
            const pago = await solicitar(`/api/pagos/paypal/${pedidoId}`);
            if (pago.estado === "pagado") {
                mostrarMensaje("Pago confirmado por PayPal.");
                await actualizarPanel();
                return;
            }
            if (!["creando", "pendiente"].includes(pago.estado)) {
                panel.hidden = true;
                boton.disabled = false;
                boton.textContent = "Intentar pagar con PayPal";
                const cancelar = panel.closest(".reservation-card").querySelector(
                    '[data-accion="cancelar"]'
                );
                if (cancelar) {
                    cancelar.disabled = false;
                }
                mostrarMensaje(
                    pago.estado === "expirado"
                        ? "La reserva venció antes de completar el pago."
                        : "El pago no se completó; puedes intentarlo nuevamente.",
                    pago.estado !== "cancelado"
                );
                return;
            }
            if (pago.estado === "creando") {
                window.setTimeout(
                    () => vigilarPago(pedidoId, panel, boton),
                    1500
                );
                return;
            }
            if (pago.estado === "capturando") {
                mostrarVerificacionPago(panel, pago);
                window.setTimeout(
                    () => vigilarPago(pedidoId, panel, boton),
                    2000
                );
                return;
            }
            mostrarPago(panel, pago);
            window.setTimeout(
                () => vigilarPago(pedidoId, panel, boton),
                3000
            );
        } catch (error) {
            mostrarMensaje(error.message, true);
            boton.disabled = false;
            boton.textContent = "Intentar pagar con PayPal";
            window.setTimeout(
                () => vigilarPago(pedidoId, panel, boton),
                5000
            );
        }
    }

    async function cargarPago(pedidoId, panel, boton) {
        panel.dataset.pedidoId = pedidoId;
        try {
            const pago = await solicitar(`/api/pagos/paypal/${pedidoId}`);
            if (pago.estado === "pendiente") {
                mostrarPago(panel, pago);
                vigilarPago(pedidoId, panel, boton);
            } else if (pago.estado === "creando") {
                const esperando = document.createElement("p");
                esperando.textContent = "Preparando el pago de PayPal…";
                panel.replaceChildren(esperando);
                panel.hidden = false;
                window.setTimeout(
                    () => vigilarPago(pedidoId, panel, boton),
                    1500
                );
            } else if (pago.estado === "capturando") {
                mostrarVerificacionPago(panel, pago);
                window.setTimeout(
                    () => vigilarPago(pedidoId, panel, boton),
                    2000
                );
            } else {
                boton.disabled = false;
                boton.textContent = "Intentar pagar con PayPal";
                const cancelar = panel.closest(".reservation-card").querySelector(
                    '[data-accion="cancelar"]'
                );
                if (cancelar) {
                    cancelar.disabled = false;
                }
            }
        } catch (error) {
            mostrarMensaje(error.message, true);
            boton.disabled = false;
        }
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
            if (boton.dataset.accion === "pagar") {
                const datos = await solicitar(
                    `/api/reservas/${boton.dataset.reservaId}/pagar`,
                    { method: "POST" }
                );
                mostrarPago(
                    boton.closest(".reservation-card").querySelector(
                        ".reservation-payment"
                    ),
                    datos
                );
                mostrarMensaje("Escanea el QR para continuar a PayPal.");
                vigilarPago(
                    datos.pedido_id,
                    boton.closest(".reservation-card").querySelector(
                        ".reservation-payment"
                    ),
                    boton
                );
            } else {
                await solicitar(
                    `/api/reservas/${boton.dataset.reservaId}/cancelar`,
                    { method: "POST" }
                );
                mostrarMensaje("Reserva cancelada; las unidades están disponibles.");
                await actualizarPanel();
            }
        } catch (error) {
            mostrarMensaje(error.message, true);
            boton.disabled = false;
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

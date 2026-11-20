(() => {
    const mensaje = document.getElementById("estado-reservas");
    const lista = document.getElementById("lista-reservas");
    const claveFolio = "reserva_id";
    let reservaId = sessionStorage.getItem(claveFolio);

    async function solicitar(ruta, opciones = {}) {
        const headers = new Headers(opciones.headers || {});
        headers.set("Content-Type", "application/json");
        if (reservaId) {
            headers.set("X-Reserva-Id", reservaId);
        }
        const respuesta = await fetch(ruta, { ...opciones, headers });
        if (respuesta.status === 204) {
            return null;
        }
        const datos = await respuesta.json();
        if (!respuesta.ok) {
            throw new Error(datos.error || "No fue posible completar la operación.");
        }
        return datos;
    }

    function mostrarMensaje(texto, error = false) {
        mensaje.textContent = texto;
        mensaje.classList.toggle("text-danger", error);
    }

    function agregarAccion(contenedor, texto, id, accion, estilo) {
        const boton = document.createElement("button");
        boton.type = "button";
        boton.className = `btn ${estilo} btn-sm`;
        boton.textContent = texto;
        boton.dataset.reservaId = id;
        boton.dataset.accion = accion;
        contenedor.append(boton);
    }

    function actualizarContadores() {
        let vencida = false;
        for (const salida of document.querySelectorAll(".contador")) {
            const limite = new Date(salida.dataset.vence).getTime();
            const faltan = Math.max(0, limite - Date.now());
            salida.textContent = `${Math.floor(faltan / 1000)} segundos`;
            vencida = vencida || faltan === 0;
        }
        if (vencida) {
            location.reload();
        }
    }

    setInterval(actualizarContadores, 1000);

    async function cargarReservas() {
        const reservas = await solicitar("/api/reservas");
        lista.replaceChildren();
        if (reservas.length === 0) {
            const vacia = document.createElement("li");
            vacia.className = "list-group-item";
            vacia.textContent = "No tienes reservas activas.";
            lista.append(vacia);
            return;
        }

        for (const reserva of reservas) {
            const elemento = document.createElement("li");
            elemento.className = "list-group-item d-flex justify-content-between align-items-center gap-3 flex-wrap";
            const detalle = document.createElement("span");
            detalle.textContent = `${reserva.producto} · ${reserva.cantidad} unidad(es) · `;
            const contador = document.createElement("p");
            contador.id = `contador-${reserva.id}`;
            contador.className = "contador mb-0";
            contador.dataset.vence = reserva.vence_en;
            detalle.append(contador);
            const acciones = document.createElement("div");
            acciones.className = "d-flex gap-2";
            agregarAccion(acciones, "Confirmar pedido", reserva.id, "confirmar", "btn-primary");
            agregarAccion(acciones, "Cancelar", reserva.id, "cancelar", "btn-outline-danger");
            elemento.append(detalle, acciones);
            lista.append(elemento);
        }
        actualizarContadores();
    }

    async function actualizarDisponibilidad() {
        const productos = await solicitar("/api/productos");
        for (const producto of productos) {
            const celda = document.querySelector(
                `[data-disponibles="${producto.id}"]`
            );
            if (celda) {
                celda.textContent = producto.disponibles;
            }
            const formulario = document.querySelector(
                `[data-producto-id="${producto.id}"]`
            );
            const mensaje = document.querySelector(
                `[data-mensaje-disponibilidad="${producto.id}"]`
            );
            if (mensaje) {
                if (producto.disponibles < 1) {
                    mensaje.textContent = "Sin disponibilidad temporal";
                } else if (producto.estado !== "Disponible") {
                    mensaje.textContent = "Agotado";
                } else {
                    mensaje.textContent = "";
                }
            }
            if (formulario) {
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

    setInterval(() => {
        actualizarDisponibilidad().catch((error) => {
            mostrarMensaje(error.message, true);
        });
    }, 5000);

    document.addEventListener("submit", async (evento) => {
        const formulario = evento.target.closest(".reservar-formulario");
        if (!formulario) {
            return;
        }
        evento.preventDefault();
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
        const boton = evento.target.closest("button[data-accion]");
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
            const respuesta = await fetch("/api/reservas/visitante", {
                method: "POST",
            });
            const datos = await respuesta.json();
            if (!respuesta.ok) {
                throw new Error(datos.error || "No se pudo crear el folio de visitante.");
            }
            reservaId = datos.reserva_id;
            sessionStorage.setItem(claveFolio, reservaId);
        }
        await actualizarPanel();
        mostrarMensaje("Tu folio de visitante está listo. Las reservas vencen en 5 minutos.");
    }

    iniciar().catch((error) => mostrarMensaje(error.message, true));
})();

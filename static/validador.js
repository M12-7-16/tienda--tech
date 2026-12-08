(() => {
    const formulario = document.querySelector("[data-validator-form]");
    const mensaje = document.querySelector("[data-validator-status]");
    if (!formulario || !mensaje) {
        return;
    }

    formulario.addEventListener("submit", async (evento) => {
        evento.preventDefault();
        const boton = formulario.querySelector("button");
        boton.disabled = true;
        mensaje.className = "validator-message";
        mensaje.textContent = "Validando folio…";
        try {
            const respuesta = await fetch("/api/admin/reservas/validar", {
                method: "POST",
                credentials: "same-origin",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    folio: formulario.elements.folio.value.trim(),
                }),
            });
            const datos = await respuesta.json();
            if (!respuesta.ok) {
                throw new Error(datos.error || "No se pudo validar la reserva.");
            }
            mensaje.classList.add("validator-message-success");
            mensaje.textContent = `${datos.folio} · ${datos.visitante} · ${datos.producto} · ${datos.cantidad} unidad(es): utilizado correctamente.`;
            formulario.reset();
            formulario.elements.folio.focus();
        } catch (error) {
            mensaje.classList.add("validator-message-error");
            mensaje.textContent = error.message;
        } finally {
            boton.disabled = false;
        }
    });
})();

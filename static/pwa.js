(() => {
    if (!("serviceWorker" in navigator)) {
        return;
    }

    navigator.serviceWorker.register("/service-worker.js").catch((error) => {
        console.error("No se pudo registrar la aplicación instalable.", error);
    });

    const boton = document.querySelector("[data-install-app]");
    const estado = document.querySelector("[data-install-status]");
    if (!boton) {
        return;
    }

    let instalacionPendiente = null;
    const instalada = window.matchMedia("(display-mode: standalone)").matches
        || window.navigator.standalone === true;

    if (instalada) {
        boton.hidden = true;
        return;
    }

    window.addEventListener("beforeinstallprompt", (evento) => {
        evento.preventDefault();
        instalacionPendiente = evento;
    });

    window.addEventListener("appinstalled", () => {
        instalacionPendiente = null;
        boton.hidden = true;
        if (estado) {
            estado.textContent = "Aplicación instalada.";
        }
    });

    boton.addEventListener("click", async () => {
        if (!estado) {
            return;
        }
        if (!instalacionPendiente) {
            estado.textContent = "En el menú del navegador, selecciona «Instalar aplicación» o «Añadir a pantalla de inicio».";
            return;
        }
        boton.disabled = true;
        try {
            await instalacionPendiente.prompt();
            const resultado = await instalacionPendiente.userChoice;
            estado.textContent = resultado.outcome === "accepted"
                ? "La aplicación se está instalando."
                : "La instalación se canceló.";
            instalacionPendiente = null;
        } catch (error) {
            estado.textContent = "No se pudo iniciar la instalación. Usa el menú del navegador.";
            console.error("No se pudo instalar la aplicación.", error);
        } finally {
            boton.disabled = false;
        }
    });
})();

(() => {
    const form = document.querySelector("[data-catalog-search-form]");
    const input = document.querySelector("[data-catalog-search]");
    const cards = Array.from(document.querySelectorAll("[data-product-card]"));
    const filters = Array.from(document.querySelectorAll("[data-category-filter]"));
    const emptyMessage = document.querySelector("[data-empty-search]");
    if (!form || !input || cards.length === 0) {
        return;
    }

    const normalizar = (valor) => valor
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLocaleLowerCase()
        .trim();

    let categoriaActiva = "*";
    const params = new URLSearchParams(window.location.search);
    input.value = params.get("q") || "";

    function filtrar() {
        const consulta = normalizar(input.value);
        let visibles = 0;
        for (const card of cards) {
            const coincideTexto = normalizar(card.dataset.productSearch || "")
                .includes(consulta);
            const coincideCategoria = categoriaActiva === "*"
                || normalizar(card.dataset.productCategory || "") === categoriaActiva;
            const visible = coincideTexto && coincideCategoria;
            card.hidden = !visible;
            visibles += Number(visible);
        }
        if (emptyMessage) {
            emptyMessage.hidden = visibles > 0;
        }
    }

    input.addEventListener("input", filtrar);
    form.addEventListener("submit", (event) => {
        event.preventDefault();
        filtrar();
        document.querySelector("#catalogo")?.scrollIntoView({ behavior: "smooth" });
    });

    for (const filter of filters) {
        filter.addEventListener("click", () => {
            categoriaActiva = filter.dataset.categoryFilter === "*"
                ? "*"
                : normalizar(filter.dataset.categoryFilter || "");
            for (const option of filters) {
                const activa = option === filter;
                option.classList.toggle("is-active", activa);
                option.setAttribute("aria-pressed", String(activa));
            }
            filtrar();
        });
    }

    filtrar();
})();

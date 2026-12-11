(() => {
    const script = document.currentScript;
    const endpoint = script?.dataset.endpoint;
    if (!endpoint) return;

    const style = document.createElement("style");
    style.textContent = `
        .persona-suggest-wrap { position: relative; }
        .persona-suggest-list { position: absolute; z-index: 1100; top: calc(100% + 4px); left: 0; right: 0; max-height: 280px; overflow-y: auto; padding: 4px; border: 1px solid #d7e1e8; border-radius: 10px; background: #fff; box-shadow: 0 12px 28px rgba(20, 42, 60, .16); }
        .persona-suggest-option { display: block; width: 100%; padding: 9px 11px; border: 0; border-radius: 7px; background: transparent; color: #20364c; text-align: left; cursor: pointer; }
        .persona-suggest-option:hover, .persona-suggest-option:focus { outline: none; background: #edf6f3; }
        .persona-suggest-name { display: block; font-weight: 650; }
        .persona-suggest-detail { display: block; margin-top: 2px; color: #64788d; font-size: .82rem; }
        .persona-suggest-empty { padding: 10px 11px; color: #64788d; font-size: .9rem; }
    `;
    document.head.append(style);

    document.querySelectorAll("[data-persona-sugerencias]").forEach((input, index) => {
        const wrapper = document.createElement("div");
        wrapper.className = "persona-suggest-wrap";
        input.parentNode.insertBefore(wrapper, input);
        wrapper.append(input);

        const list = document.createElement("div");
        list.className = "persona-suggest-list";
        list.id = `persona-sugerencias-${index}`;
        list.setAttribute("role", "listbox");
        list.hidden = true;
        wrapper.append(list);
        input.setAttribute("autocomplete", "off");
        input.setAttribute("aria-autocomplete", "list");
        input.setAttribute("aria-controls", list.id);
        input.setAttribute("aria-expanded", "false");

        let timer;
        let activeIndex = -1;
        let controller;
        let options = [];

        const cerrar = () => {
            list.hidden = true;
            input.setAttribute("aria-expanded", "false");
            input.removeAttribute("aria-activedescendant");
            activeIndex = -1;
        };

        const seleccionar = (persona) => {
            const consulta = input.value.trim();
            const pareceRut = /^[\d.kK\-\s]+$/.test(consulta);
            input.value = pareceRut && persona.rut ? persona.rut : persona.nombre;
            cerrar();
            input.focus();
        };

        const mostrar = (personas) => {
            list.replaceChildren();
            options = [];
            if (!personas.length) {
                const empty = document.createElement("div");
                empty.className = "persona-suggest-empty";
                empty.textContent = "No encontramos personas con esos datos.";
                list.append(empty);
            } else {
                personas.forEach((persona) => {
                    const button = document.createElement("button");
                    button.type = "button";
                    button.className = "persona-suggest-option";
                    button.setAttribute("role", "option");
                    button.id = `${list.id}-opcion-${options.length}`;
                    const name = document.createElement("span");
                    name.className = "persona-suggest-name";
                    name.textContent = persona.nombre || "Persona sin nombre";
                    button.append(name);
                    const detail = document.createElement("span");
                    detail.className = "persona-suggest-detail";
                    detail.textContent = [persona.rut ? `RUT: ${persona.rut}` : "", persona.rol || ""]
                        .filter(Boolean).join(" · ");
                    button.append(detail);
                    button.addEventListener("click", () => seleccionar(persona));
                    list.append(button);
                    options.push(button);
                });
            }
            list.hidden = false;
            input.setAttribute("aria-expanded", "true");
        };

        input.addEventListener("input", () => {
            window.clearTimeout(timer);
            if (controller) controller.abort();
            const consulta = input.value.trim();
            if (consulta.length < 2) {
                cerrar();
                return;
            }
            timer = window.setTimeout(async () => {
                const params = new URLSearchParams({q: consulta, ambito: input.dataset.personaAmbito || "residentes"});
                const condoSelector = input.dataset.personaCondominio;
                if (condoSelector) {
                    const condominio = document.querySelector(condoSelector)?.value;
                    if (condominio) params.set("condominio", condominio);
                }
                controller = new AbortController();
                try {
                    const response = await fetch(`${endpoint}?${params}`, {
                        headers: {"X-Requested-With": "XMLHttpRequest"},
                        signal: controller.signal,
                    });
                    if (!response.ok) throw new Error("La búsqueda no está disponible.");
                    const data = await response.json();
                    mostrar(data.resultados || []);
                } catch (error) {
                    if (error.name !== "AbortError") cerrar();
                }
            }, 220);
        });

        input.addEventListener("keydown", (event) => {
            if (list.hidden) return;
            if (event.key === "ArrowDown" && options.length) {
                event.preventDefault();
                activeIndex = (activeIndex + 1) % options.length;
            } else if (event.key === "ArrowUp" && options.length) {
                event.preventDefault();
                activeIndex = (activeIndex - 1 + options.length) % options.length;
            } else if (event.key === "Escape") {
                cerrar();
                return;
            } else if (event.key === "Enter" && activeIndex >= 0) {
                event.preventDefault();
                options[activeIndex].click();
                return;
            } else {
                return;
            }
            options.forEach((option, i) => option.setAttribute("aria-selected", i === activeIndex ? "true" : "false"));
            input.setAttribute("aria-activedescendant", options[activeIndex].id);
        });

        input.addEventListener("blur", () => window.setTimeout(cerrar, 120));
        document.addEventListener("click", (event) => {
            if (!wrapper.contains(event.target)) cerrar();
        });
    });
})();

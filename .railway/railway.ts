import { defineRailway, github, project, service } from "railway/iac";

// Configuración del backend en Railway (antes railway.toml). Un push NO la
// aplica: después de cambiarla hay que correr `railway config plan`, revisar y
// `railway config apply`.
//
// El nombre parcial limita este archivo a su propio servicio: nunca toca ni
// borra la base de datos ni Redis, que no están declarados aquí.
export const partial = "frostbyte-backend";

export default defineRailway(() => {
  const backend = service("frostbyte-backend", {
    source: github("Jjat00/frostbyte-backend", { branch: "main", checkSuites: false }),
    build: {
      builder: "NIXPACKS",
      buildEnvironment: "V3",
      buildCommand: "pip install -r requirements.txt",
    },
    start:
      "python manage.py migrate && python manage.py seed_cocktail_histories && python manage.py seed_food && python manage.py collectstatic --noinput && daphne -b 0.0.0.0 -p $PORT config.asgi:application",
    // Si el proceso se congela, config/liveness.py lo termina con código 1 y
    // Railway lo vuelve a levantar.
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 10 },
    replicas: { "us-east4-eqdc4a": 1 },
  });

  return project("Frostbyte", {
    // Las variables se siguen manejando en Railway, no aquí.
    variables: { managed: false },
    resources: [backend],
  });
});

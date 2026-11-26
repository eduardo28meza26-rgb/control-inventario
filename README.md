# Sistema de Control de Producción e Inventario

Aplicación web en Python para controlar el stock, las ventas y las bobinas de una planta de plásticos.

## Tecnologías
- Python 3.10 o superior (biblioteca estándar)
- SQLite
- JavaScript, HTML y CSS

## Funcionalidades
- Stock por medida, con entradas, salidas y alertas de stock bajo
- Validación: no permite sacar más stock del disponible
- Registro y verificación de bobinas
- Usuarios con roles (admin y operador)
- Anulación de registros, guardando usuario y fecha
- Respaldos automáticos y exportación a CSV

## Cómo ejecutarlo
1. Ejecutar `python app.py`.
2. Se abre en http://localhost:8000.
3. La primera vez, crear el usuario administrador.

## Autor
Janpier Eduardo Almonacid Meza
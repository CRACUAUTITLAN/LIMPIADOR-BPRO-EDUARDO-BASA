import streamlit as st
import pandas as pd
import numpy as np
import io
import re
import time
from datetime import datetime
from decimal import Decimal, getcontext, ROUND_HALF_UP
from scipy.optimize import milp, LinearConstraint, Bounds

# ======================================================
# CONFIGURACIÓN INICIAL
# ======================================================
getcontext().prec = 12

# ======================================================
# 1. FUNCIONES AUXILIARES (LÓGICA PURA)
# ======================================================
def clean_client_name(text):
    if not isinstance(text, str): return str(text)
    return re.sub(r'[^\w\s]', '', text).strip()

def clean_currency_str(val):
    if pd.isna(val) or val == "": return Decimal(0)
    s = str(val).replace('$', '').replace(',', '').strip()
    s = re.sub(r'[^\d.-]', '', s) 
    try: return Decimal(s)
    except: return Decimal(0)

def is_valid_date(value):
    try:
        pd.to_datetime(value, dayfirst=True)
        return True
    except: return False

def safe_get(row, index, default=None):
    try:
        val = row[index]
        return default if (pd.isna(val) or val == "") else val
    except: return default

def get_mes_espanol(fecha):
    meses = {1:"ENERO", 2:"FEBRERO", 3:"MARZO", 4:"ABRIL", 5:"MAYO", 6:"JUNIO", 
             7:"JULIO", 8:"AGOSTO", 9:"SEPTIEMBRE", 10:"OCTUBRE", 11:"NOVIEMBRE", 12:"DICIEMBRE"}
    return meses.get(fecha.month, "DESCONOCIDO")

def is_number(s):
    try: float(str(s).replace(',', '')); return True
    except: return False

def process_vendedores_file(uploaded_file):
    df = pd.read_excel(uploaded_file, header=None)
    vendedores_map = {}
    current_vendedor = "SIN VENDEDOR"
    
    for _, row in df.iterrows():
        texto = str(safe_get(row, 0, "")).strip()
        if not texto or len(texto) < 3 or texto.lower() in ["venta", "nan", "total", "iva"]: continue

        if any(c.isdigit() for c in texto):
            factura = texto
            # Columna B (índice 1) = Venta, Columna F (índice 5) = Devolución, Columna J (índice 9) = Neto
            col_b = clean_currency_str(safe_get(row, 1, 0))
            col_f = clean_currency_str(safe_get(row, 5, 0))
            col_j = clean_currency_str(safe_get(row, 9, 0))

            # Solo guardamos si realmente tuvo venta, devolución o neto en esa factura
            if abs(col_b) > Decimal("0.01") or abs(col_f) > Decimal("0.01") or abs(col_j) > Decimal("0.01"):
                vendedores_map.setdefault(factura, []).append({
                    "VENDEDOR": current_vendedor,
                    "NETO": col_j
                })
        else:
            current_vendedor = texto
            
    return vendedores_map

def process_main_bpro(uploaded_file):
    try: xls = pd.read_excel(uploaded_file, sheet_name=None, header=None)
    except: xls = pd.read_excel(uploaded_file, sheet_name=None, header=None, engine="xlrd")
    
    rows = []
    current_client, current_factura, current_fecha = None, None, None
    current_tipo, current_almacen = None, None
    factura_total_global = Decimal(0)

    for _, df in xls.items():
        data = df.values.tolist()
        for row in data:
            col_a = str(safe_get(row, 0, "")).strip()
            col_b = str(safe_get(row, 1, "")).strip()
            
            if "Utilidad" in col_b:
                current_client = clean_client_name(col_a)
                current_factura = None
                continue
            if col_a.startswith("Totales"):
                current_client, current_factura = None, None
                continue

            col_c = safe_get(row, 2)
            val_b = safe_get(row, 1, "")
            
            if (col_a.startswith("DA") or is_number(val_b)) and is_valid_date(col_c):
                current_factura = col_a
                current_fecha = col_c
                current_tipo = safe_get(row, 3)
                current_almacen = safe_get(row, 4)
                factura_total_global = clean_currency_str(safe_get(row, 6, 0))
                continue

            if col_a in ["ID Parte", "nan", "", "Diario de Ventas", "Página"]: continue

            if current_client and current_factura:
                # Columna H = índice 7 (Venta Subtotal en BPro)
                subtotal = clean_currency_str(safe_get(row, 7, 0))
                utilidad = clean_currency_str(safe_get(row, 10, 0))

                rows.append({
                    "SUCURSAL": "PENDIENTE",
                    "CLIENTE": current_client,
                    "FACTURA": current_factura,
                    "GLOBAL_TOTAL_BPRO": factura_total_global,
                    "NP": col_a,
                    "DESCR": col_b,
                    "LINEA": str(safe_get(row, 2, "")),
                    "FECHA": current_fecha,
                    "TIPO": current_tipo,
                    "ALMACEN": current_almacen,
                    "CANTIDAD": safe_get(row, 3, 0),
                    "COSTO": safe_get(row, 4, 0),
                    "PRECIO": safe_get(row, 5, 0),
                    "COSTO DE VENTA": safe_get(row, 6, 0),
                    "VENTA SUBTOTAL": subtotal,
                    "IVA": safe_get(row, 8, 0),
                    "VENTA TOTAL": safe_get(row, 9, 0),
                    "UTILIDAD": utilidad
                })
    return pd.DataFrame(rows)

def resolver_factura_milp(vals_centavos, metas_centavos, time_limit=3.0):
    """
    Resuelve la asignación exacta de partidas a vendedores usando
    Programación Lineal Entera Mixta (MILP).
    Minimiza el error absoluto total entre lo asignado y la meta de cada vendedor.
    """
    n = len(vals_centavos)
    k = len(metas_centavos)
    
    # Variables:
    # - n * k variables binarias x[i, v] (1 si la partida i es del vendedor v)
    # - k variables continuas e_pos[v] >= 0 (exceso sobre la meta)
    # - k variables continuas e_neg[v] >= 0 (faltante respecto a la meta)
    num_bin = n * k
    num_vars = num_bin + 2 * k
    
    # Función objetivo: minimizar la suma de errores (e_pos + e_neg)
    c = np.zeros(num_vars, dtype=float)
    c[num_bin:] = 1.0
    
    # Integridad: 1 = binaria, 0 = continua
    integrality = np.zeros(num_vars, dtype=int)
    integrality[:num_bin] = 1
    
    # Límites de las variables
    lb = np.zeros(num_vars, dtype=float)
    ub = np.full(num_vars, np.inf, dtype=float)
    ub[:num_bin] = 1.0
    bounds = Bounds(lb, ub)
    
    # Matriz de restricciones:
    # - Primeras n filas: cada partida se asigna exactamente a 1 vendedor
    # - Siguientes k filas: suma(val_i * x[i, v]) - e_pos[v] + e_neg[v] = meta[v]
    A = np.zeros((n + k, num_vars), dtype=float)
    b_eq = np.zeros(n + k, dtype=float)
    
    for i in range(n):
        for v in range(k):
            A[i, i * k + v] = 1.0
        b_eq[i] = 1.0
        
    for v in range(k):
        for i in range(n):
            A[n + v, i * k + v] = float(vals_centavos[i])
        A[n + v, num_bin + v] = -1.0       # -e_pos[v]
        A[n + v, num_bin + k + v] = 1.0    # +e_neg[v]
        b_eq[n + v] = float(metas_centavos[v])
        
    constraints = LinearConstraint(A, b_eq, b_eq)
    
    res = milp(
        c=c,
        integrality=integrality,
        bounds=bounds,
        constraints=constraints,
        options={"time_limit": time_limit}
    )
    
    if res.x is None:
        return None, None
        
    # Extraer índice del vendedor ganador para cada partida
    x_mat = res.x[:num_bin].reshape((n, k))
    asignaciones = np.argmax(x_mat, axis=1)
    error_total_pesos = res.fun / 100.0
    
    return asignaciones, error_total_pesos

def apply_vendor_logic_exact(df, mapa_vendedores):
    df["VENDEDOR"] = "Sin Vendedor"
    grouped = df.groupby("FACTURA")
    auditoria_compartidas = []
    
    for factura, g in grouped:
        indices = g.index.tolist()
        candidatos = mapa_vendedores.get(factura, [])
        if not candidatos:
            continue

        # Agrupamos el neto (Columna J) por vendedor, conservando incluso los que netean a $0.00
        metas_por_vendedor = {}
        for c in candidatos:
            vend = c["VENDEDOR"]
            metas_por_vendedor[vend] = metas_por_vendedor.get(vend, Decimal(0)) + c["NETO"]
        
        if not metas_por_vendedor:
            continue

        # Calculamos el subtotal real de la factura sumando las partidas (Columna H)
        vals_centavos = [
            int((Decimal(str(g.at[idx, "VENTA SUBTOTAL"])) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            for idx in indices
        ]
        suma_factura_centavos = sum(vals_centavos)

        # Caso rápido (para TODOS): 1 solo vendedor y su Columna J cuadra con la Columna H (incluyendo $0.00 = $0.00)
        if len(metas_por_vendedor) == 1:
            unico_vendedor = next(iter(metas_por_vendedor.keys()))
            meta_unica_centavos = int((metas_por_vendedor[unico_vendedor] * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            
            if abs(suma_factura_centavos - meta_unica_centavos) <= 5:
                df.loc[indices, "VENDEDOR"] = unico_vendedor
                continue

        # Caso exacto MILP (para TODOS): factura compartida O diferencia entre Col J y Col H
        vendedores_lista = list(metas_por_vendedor.keys())
        metas_centavos = [
            int((metas_por_vendedor[v] * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            for v in vendedores_lista
        ]

        # Si sobra monto sin asignar en la factura, creamos la bolsa "Sin Vendedor" por la diferencia
        remanente_centavos = suma_factura_centavos - sum(metas_centavos)
        if abs(remanente_centavos) > 5:
            vendedores_lista.append("Sin Vendedor")
            metas_centavos.append(remanente_centavos)

        asignaciones, error_pesos = resolver_factura_milp(vals_centavos, metas_centavos)

        if asignaciones is not None:
            for idx, v_idx in zip(indices, asignaciones):
                df.at[idx, "VENDEDOR"] = vendedores_lista[v_idx]
            auditoria_compartidas.append({
                "FACTURA": factura,
                "VENDEDORES": ", ".join(vendedores_lista),
                "PARTIDAS": len(indices),
                "ERROR_TOTAL_MXN": round(error_pesos, 2)
            })
        else:
            vendedor_mayor = max(metas_por_vendedor.items(), key=lambda x: abs(x[1]))[0]
            df.loc[indices, "VENDEDOR"] = vendedor_mayor
            auditoria_compartidas.append({
                "FACTURA": factura,
                "VENDEDORES": ", ".join(vendedores_lista),
                "PARTIDAS": len(indices),
                "ERROR_TOTAL_MXN": -1.0
            })

    return df, pd.DataFrame(auditoria_compartidas)

# ======================================================
# 2. FUNCIÓN PRINCIPAL DE VISTA
# ======================================================
def show():
    st.header("🏭 Generador Base Ventas (BPro)")
    st.markdown("---")

    if 'id_limpieza' not in st.session_state:
        st.session_state['id_limpieza'] = 0

    def reset_all():
        st.session_state['id_limpieza'] += 1

    # --- INTERFAZ DE CONFIGURACIÓN ---
    st.markdown("### 1. Configuración General")
    
    col_conf1, col_conf2, col_conf3, col_conf4 = st.columns(4)

    with col_conf1:
        sucursal = st.selectbox("🏢 Sucursal:", ["TULTITLAN", "CUAUTITLAN"])

    with col_conf2:
        lista_meses = ["ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO", "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE"]
        
        # 🧠 LÓGICA INTELIGENTE: Obtenemos el mes actual del sistema (1 al 12)
        mes_actual_idx = datetime.now().month - 1
        
        mes_trabajo = st.selectbox("📆 Mes de Trabajo:", lista_meses, index=mes_actual_idx)

    with col_conf3:
        anio_actual_sistema = str(datetime.now().year)
        anio_texto = st.text_input("📅 Año de Trabajo:", value=anio_actual_sistema)

    with col_conf4:
        st.write("") 
        st.write("") 
        st.button("🗑️ LIMPIAR / NUEVA BASE", on_click=reset_all, type="primary", use_container_width=True)

    st.info(f"🎯 Motor Exacto MILP Global Activado (Col J vs Col H). Procesando afectaciones exclusivas para el mes de: **{mes_trabajo}**")
    st.markdown("---")

    # --- CARGA DE ARCHIVOS DINÁMICA ---
    uid = st.session_state['id_limpieza']
    st.markdown("### 2. Carga de Archivos")

    file_acumulada = None
    
    if mes_trabajo == "ENERO":
        col1, col2, col3 = st.columns(3)
        with col1: file_bpro = st.file_uploader("1. BPro (.xls)", type=["xls", "xlsx"], key=f"b_{uid}")
        with col2: file_vend = st.file_uploader("2. Vendedores (.xls/x)", type=["xls", "xlsx"], key=f"v_{uid}")
        with col3: file_cat = st.file_uploader("3. Catálogo (.xlsx)", type=["xlsx", "xls"], key=f"c_{uid}")
    else:
        col0, col1, col2, col3 = st.columns(4)
        with col0: file_acumulada = st.file_uploader("0. Base Acumulada (.xlsx)", type=["xlsx", "xls"], key=f"a_{uid}")
        with col1: file_bpro = st.file_uploader("1. BPro Nuevo (.xls)", type=["xls", "xlsx"], key=f"b_{uid}")
        with col2: file_vend = st.file_uploader("2. Vend. Nuevo (.xls/x)", type=["xls", "xlsx"], key=f"v_{uid}")
        with col3: file_cat = st.file_uploader("3. Catálogo (.xlsx)", type=["xlsx", "xls"], key=f"c_{uid}")

    # --- BOTÓN DE EJECUCIÓN ---
    if st.button("🚀 GENERAR BASE MAESTRA"):
        if not (file_bpro and file_vend and file_cat):
            st.warning("⚠️ Sube los archivos requeridos (BPro, Vendedores, Catálogo).")
        elif mes_trabajo != "ENERO" and not file_acumulada:
            st.warning(f"⚠️ Has seleccionado el mes de {mes_trabajo}. Es OBLIGATORIO subir tu 'Base Acumulada' en la primera casilla.")
        else:
            prog_bar = st.progress(0, text="Iniciando...")
            try:
                prog_bar.progress(10, text="📖 Leyendo Vendedores (Columna J)...")
                mapa = process_vendedores_file(file_vend)
                
                prog_bar.progress(30, text="🏭 Leyendo BPro (Columna H)...")
                df = process_main_bpro(file_bpro)
                
                if df.empty:
                    st.error("Error: BPro vacío.")
                else:
                    df["SUCURSAL"] = sucursal
                    
                    prog_bar.progress(60, text="🧮 Asignando Vendedores (Motor Exacto MILP)...")
                    df, df_audit = apply_vendor_logic_exact(df, mapa)
                    
                    prog_bar.progress(80, text="📚 Cruzando Catálogo...")
                    
                    # 1. CARGA SEGURA DEL CATÁLOGO
                    df_cat = pd.read_excel(file_cat)
                    df_cat["NP"] = df_cat["NP"].astype(str).str.strip()
                    df_cat = df_cat.drop_duplicates(subset=['NP'], keep='first')
                    
                    # 2. LIMPIEZA DE LA BASE BPRO
                    df["NP"] = df["NP"].astype(str).str.strip()
                    # 🛑 SE ELIMINÓ df.drop_duplicates() AQUÍ PARA PERMITIR DUPLICADOS LEGALES EN FACTURAS
                    
                    # 3. CRUCE SEGURO 1 a 1
                    df_final = pd.merge(df, df_cat[['NP', 'LINEA', 'CATEGORIA']], on='NP', how='left', suffixes=('_orig', '_new'))
                    
                    # POST-PROCESAMIENTO
                    mask_nocat = df_final['CATEGORIA'].isna()
                    df_final.loc[mask_nocat, 'DESCR'] = 'X DEFINIR'
                    df_final['CATEGORIA'] = df_final['CATEGORIA'].fillna('X DEFINIR')
                    df_final['LINEA'] = np.where(df_final['LINEA_new'].notna(), df_final['LINEA_new'], df_final['LINEA_orig'])
                    
                    for col in ["CANTIDAD", "COSTO DE VENTA", "VENTA SUBTOTAL", "UTILIDAD"]:
                        df_final[col] = pd.to_numeric(df_final[col], errors="coerce").fillna(0)

                    mask_err = (df_final["CANTIDAD"] < 0) & (df_final["COSTO DE VENTA"] > 0)
                    df_final.loc[mask_err, "COSTO DE VENTA"] *= -1
                    df_final.loc[mask_err, "UTILIDAD"] = df_final.loc[mask_err, "VENTA SUBTOTAL"] - df_final.loc[mask_err, "COSTO DE VENTA"]

                    df_final["FECHA_DT"] = pd.to_datetime(df_final["FECHA"], dayfirst=True, errors="coerce")
                    if anio_texto.isdigit():
                        df_final = df_final[df_final["FECHA_DT"].dt.year == int(anio_texto)]
                    
                    df_final["año"] = df_final["FECHA_DT"].dt.year
                    df_final["mes"] = df_final["FECHA_DT"].apply(get_mes_espanol)
                    df_final["FECHA"] = df_final["FECHA_DT"].apply(lambda x: x.strftime('%d/%m/%Y') if pd.notnull(x) else "Sin Fecha")
                    
                    # ==============================================================================
                    # 🌟 LÓGICA DE INTEGRACIÓN MENSUAL (BASE ACUMULADA)
                    # ==============================================================================
                    if mes_trabajo != "ENERO":
                        prog_bar.progress(90, text=f"🔄 Integrando con Acumulado (Sobrescribiendo {mes_trabajo})...")
                        df_acum = pd.read_excel(file_acumulada)
                        
                        df_acum = df_acum[df_acum["mes"] != mes_trabajo]
                        
                        df_final = pd.concat([df_acum, df_final], ignore_index=True)

                        df_final["FECHA_DT"] = pd.to_datetime(df_final["FECHA"], dayfirst=True, errors="coerce")
                    # ==============================================================================
                    
                    # ==============================================================================
                    # 🛠️ REGLAS DE NEGOCIO FINALES PARA SUCURSALES
                    # ==============================================================================
                    
                    # Se limpian los strings para evitar que espacios invisibles arruinen la búsqueda
                    df_final["VENDEDOR"] = df_final["VENDEDOR"].astype(str).str.strip()
                    df_final["ALMACEN"] = df_final["ALMACEN"].astype(str).str.strip()
                    
                    # 1. Regla: Guadalupe Leonela -> TULTITLAN
                    mask_leonela = df_final["VENDEDOR"] == "GUADALUPE LEONELA EDWAR BAUTISTA"
                    df_final.loc[mask_leonela, "SUCURSAL"] = "TULTITLAN"
                    
                    # 2. Regla: Juan Pablo y Daniela -> BAJIO
                    vendedores_bajio = ["JUAN PABLO RODRIGUEZ LOREDO", "DANIELA OLGUIN MARTINEZ", "DAVID ULISES CASTRO ROJAS", "JOEL VEGA SANCHEZ", "VICTOR GARCIA RAMOS"]
                    mask_vendedores_bajio = df_final["VENDEDOR"].isin(vendedores_bajio)
                    df_final.loc[mask_vendedores_bajio, "SUCURSAL"] = "BAJIO"
                    
                    # 3. Regla: Almacenes específicos -> BAJIO
                    almacenes_bajio = ["BISONTE SLP", "ALM. UTEP SAN LUIS"]
                    mask_almacenes_bajio = df_final["ALMACEN"].isin(almacenes_bajio)
                    df_final.loc[mask_almacenes_bajio, "SUCURSAL"] = "BAJIO"
                    
                    # ==============================================================================

                    # ORDEN FINAL Y LIMPIEZA DE COLUMNAS
                    df_final = df_final.sort_values(by=['FECHA_DT', 'CLIENTE'])

                    cols_fin = ["SUCURSAL", "CLIENTE", "FACTURA", "VENDEDOR", "NP", "DESCR", "CATEGORIA", "LINEA", "FECHA", "año", "mes", "TIPO", "ALMACEN", "CANTIDAD", "COSTO", "PRECIO", "COSTO DE VENTA", "VENTA SUBTOTAL", "IVA", "VENTA TOTAL", "UTILIDAD"]
                    for c in cols_fin:
                        if c not in df_final.columns: df_final[c] = 0
                    df_final = df_final[cols_fin]

                    prog_bar.progress(100, text="✅ Listo.")
                    time.sleep(0.5)
                    prog_bar.empty()
                    
                    st.success(f"¡Base de {mes_trabajo} generada e integrada con éxito! (Total: {len(df_final)} registros)")

                    if not df_audit.empty:
                        descuadres = df_audit[df_audit["ERROR_TOTAL_MXN"] > 0.05]
                        if descuadres.empty:
                            st.success(f"🎯 {len(df_audit)} facturas compartidas o parciales cuadradas al centavo.")
                        else:
                            st.warning(f"⚠️ {len(descuadres)} de {len(df_audit)} facturas auditadas presentan diferencia contra la Columna J:")
                            st.dataframe(descuadres)

                    st.dataframe(df_final.tail(10)) 
                    
                    buffer = io.BytesIO()
                    with pd.ExcelWriter(buffer, engine='openpyxl') as writer:
                        df_final.to_excel(writer, index=False, sheet_name='Datos')
                    
                    nombre_archivo = f"{sucursal}_Ventas_{anio_texto}_MASTER.xlsx"
                    
                    st.download_button(f"📥 Descargar {nombre_archivo}", data=buffer.getvalue(), 
                                         file_name=nombre_archivo,
                                         mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            except Exception as e:
                st.error(f"Error procesando la información: {e}")

//! Read float tensors from an ONNX file. Covers only the protobuf fields that
//! hold the constants of a Silero model.

pub(crate) struct Tensor<'a> {
    pub name: &'a str,
    pub shape: Vec<u64>,
    pub raw: &'a [u8],
}

impl Tensor<'_> {
    pub fn values(&self) -> Vec<f32> {
        let words = self.raw.as_chunks::<4>().0;
        words.iter().map(|&word| f32::from_le_bytes(word)).collect()
    }
}

/// The float constants of each graph in the file, one list per graph.
/// `None` if the bytes are not an ONNX model.
pub(crate) fn graphs(model: &[u8]) -> Option<Vec<Vec<Tensor<'_>>>> {
    let mut found = Vec::new();
    for field in fields(model)? {
        if let (7, Value::Bytes(graph)) = field {
            read_graph(graph, &mut found)?;
        }
    }
    Some(found)
}

fn read_graph<'a>(graph: &'a [u8], found: &mut Vec<Vec<Tensor<'a>>>) -> Option<()> {
    let mut tensors = Vec::new();
    for field in fields(graph)? {
        match field {
            (1, Value::Bytes(node)) => read_node(node, &mut tensors, found)?,
            (5, Value::Bytes(tensor)) => tensors.extend(read_tensor(tensor, None)?),
            _ => {}
        }
    }
    found.push(tensors);
    Some(())
}

fn read_node<'a>(
    node: &'a [u8],
    tensors: &mut Vec<Tensor<'a>>,
    found: &mut Vec<Vec<Tensor<'a>>>,
) -> Option<()> {
    let mut output = None;
    for field in fields(node)? {
        match field {
            (2, Value::Bytes(name)) => output = str::from_utf8(name).ok(),
            (5, Value::Bytes(attribute)) => {
                for field in fields(attribute)? {
                    match field {
                        // A Constant node. Its name is that of the output.
                        (5, Value::Bytes(tensor)) => tensors.extend(read_tensor(tensor, output)?),
                        // A branch of an If node.
                        (6, Value::Bytes(graph)) => read_graph(graph, found)?,
                        _ => {}
                    }
                }
            }
            _ => {}
        }
    }
    Some(())
}

/// Returns an empty option for a type other than float.
fn read_tensor<'a>(tensor: &'a [u8], output: Option<&'a str>) -> Option<Option<Tensor<'a>>> {
    const FLOAT: u64 = 1;
    let (mut shape, mut kind, mut name, mut raw) = (Vec::new(), 0, output, None);
    for field in fields(tensor)? {
        match field {
            (1, Value::Int(size)) => shape.push(size),
            (1, Value::Bytes(mut packed)) => {
                while !packed.is_empty() {
                    shape.push(varint(&mut packed)?);
                }
            }
            (2, Value::Int(value)) => kind = value,
            (8, Value::Bytes(value)) => name = output.or(str::from_utf8(value).ok()),
            (9, Value::Bytes(value)) => raw = Some(value),
            _ => {}
        }
    }
    Some(match (kind, name, raw) {
        (FLOAT, Some(name), Some(raw)) => Some(Tensor { name, shape, raw }),
        _ => None,
    })
}

enum Value<'a> {
    Int(u64),
    Bytes(&'a [u8]),
}

fn fields(mut data: &[u8]) -> Option<Vec<(u64, Value<'_>)>> {
    let mut found = Vec::new();
    while !data.is_empty() {
        let key = varint(&mut data)?;
        let size = match key & 7 {
            0 => {
                found.push((key >> 3, Value::Int(varint(&mut data)?)));
                continue;
            }
            1 => 8,
            2 => usize::try_from(varint(&mut data)?).ok()?,
            5 => 4,
            _ => return None,
        };
        found.push((key >> 3, Value::Bytes(data.split_off(..size)?)));
    }
    Some(found)
}

fn varint(data: &mut &[u8]) -> Option<u64> {
    let mut value = 0;
    for shift in (0..64).step_by(7) {
        let byte = *data.split_off_first()?;
        value |= u64::from(byte & 0x7f) << shift;
        if byte < 0x80 {
            return Some(value);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bytes(field: u8, value: &[u8]) -> Vec<u8> {
        let mut out = vec![field << 3 | 2];
        let mut size = value.len();
        while size > 0x7f {
            out.push(size as u8 | 0x80);
            size >>= 7;
        }
        out.push(size as u8);
        out.extend(value);
        out
    }

    fn tensor(name: &str, values: &[f32]) -> Vec<u8> {
        let raw: Vec<u8> = values
            .iter()
            .flat_map(|value| value.to_le_bytes())
            .collect();
        let shape = [1 << 3, values.len() as u8, 2 << 3, 1];
        [&shape[..], &bytes(8, name.as_bytes()), &bytes(9, &raw)].concat()
    }

    #[test]
    fn find_the_constants_of_every_branch() {
        let constant = bytes(
            1,
            &[bytes(2, b"inner"), bytes(5, &bytes(5, &tensor("", &[1.5])))].concat(),
        );
        let branch = bytes(1, &bytes(5, &bytes(6, &constant)));
        let model = bytes(7, &[branch, bytes(5, &tensor("outer", &[2., 3.]))].concat());
        let graphs = graphs(&model).unwrap();
        let seen: Vec<_> = graphs
            .iter()
            .flatten()
            .map(|t| (t.name, t.shape[0], t.values()))
            .collect();
        assert_eq!(seen, [("inner", 1, vec![1.5]), ("outer", 2, vec![2., 3.])]);
    }

    #[test]
    fn reject_a_truncated_or_foreign_file() {
        let model = bytes(7, &bytes(5, &tensor("weight", &[1.; 300])));
        assert!(graphs(&model).is_some());
        for end in 1..model.len() {
            assert!(graphs(&model[..end]).is_none(), "{end} bytes");
        }
        assert!(graphs(b"\x7fELF, not a model").is_none());
    }
}

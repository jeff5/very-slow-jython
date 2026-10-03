"""
This module provides Python classes that can be used to describe
specialised Java classes needed by the AST generated from ASDL
and in the parser we generate with pegen.

Here we place specialised variants of the base types such as
`JavaPseudoEnum` used to create a JavaClass that behaves almost like a
Java-enum but that may extend a base class. We also specialise
memoized methods for our generated parser. This allows us to keep the
main javagen free of the application, and of a reasonable size.

You can find an example of use at the end of this file.  The primary
use case is probably to have one or several instances of `JavaClass`,
where you may add `JavaVariable`s as fields and `JavaMethod`s.
`JavaVariable`s are also used to represent parameters of methods.

Much of this code originated in Tobias Kohn's Java-pegen project. It
has been extensively adapted for use in Jython.
"""

from collections.abc import Iterable
from typing import Callable, Optional, TypeAlias

from .javagen import (JavaClass, JavaClassOrInterface, JavaField,
        JavaInterface, JavaMethod, JavaType, JavaVariable,
        JAVA_PRIMITIVES, PUBLIC, PUBLIC_FINAL,
        LIST, LIST_IMPL, MAP, MAP_IMPL)


class JavaPseudoEnum(JavaClass):
    """
    This is not really an enum as we need the ability to have a specific base class.
    """

    def __init__(
            self,
            name: str,
            modifiers: Iterable[str] = (),
            base: str|JavaClass|None = None,
            **kwds
        ):
        # TODO Deal with visitable at ASDL level. (Not Java idea.)
        super().__init__(name, modifiers, base, visitable=False, **kwds)

        self.values: list[tuple[str, list]] = []

        self.add(JavaField('name', 'String', ('private', 'final')))
        self.add(JavaMethod('toString', 'String', ('public',), body='return this.name;'))
        self.add(JavaMethod('valueOf', self, ('public',), JavaVariable('s', 'String'), body=self._get_valueOf_method))

    def add(self, item):
        if isinstance(item, str):
            self.add_value(item, [])
        else:
            super().add(item)

    def add_value(self, value: str, args: Optional[list] = None):
        if args is None:
            args = []
        if isinstance(value, str) and value != '':
            for i, (n, a) in enumerate(self.values):
                if n == value:
                    self.values[i] = (value, args)
                    return
        self.values.append( (value, args) )

    def _get_valueOf_method(self) -> str:
        """
        Creates and returns the code body for the `valueOf`-method.
        """
        code = []
        for (value, _) in self.values:
            code.append(f"if (s.equals(\"{value}\"))\n      return {value};")
        code.append("throw new IllegalArgumentException(s);")
        return '    ' + '\n    '.join(code)

    def _get_values(self) -> str:
        """
        Creates the code for the value definitions that will be inserted into the class.
        """
        code = []
        for (value, args) in self.values:
            args = [f"\"{value}\""] + args
            code.append(f"  public static final {self.name} {value} = new {self.name}({', '.join(args)});")
        return '\n'.join(code)


class JavaVisitor(JavaClass):
    """
    Represents an actual visitor. Add the classes for which there
    should be a visit*() method by calls to add_visit_method().
    """
    def __init__(
            self,
            name: str,
            base:JavaClass = None,
            **kwds
    ):
        super().__init__(name, PUBLIC, base, visitable=False, **kwds)

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod('visit', 'void', PUBLIC, JavaVariable('node', item),
                       body='// TODO visit fields of a ' + repr(item))
        )


class JavaVisitorInterface(JavaInterface):
    """
    Represents the interface visitors must implement. Add the classes
    for which there should be a visit*() method by calls to
    add_visit_method().
    """

    def add_visit_method(self, item: JavaClass):
        """Add a method implementation corresponding to the class"""
        self.methods.append(
            JavaMethod('visit', 'void', PUBLIC, JavaVariable('node', item))
        )
        item.methods.append(
            JavaMethod('accept', 'void', PUBLIC, JavaVariable('visitor', self),
                       body = 'visitor.visit(this);')
        )


class JavaMemoizedMethod(JavaMethod):
    """
    A memoized method 'wraps' the actual method and stores any results (other than 'null') in a cache to be
    retrieved later if the method is called with the same argument.

    You should specify a hash_arg that is used to write and look up the memoization.  Otherwise, the function will
    simply go for the first argument, which is most probably not what you want, but serves the purpose of showing
    how it works.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            name: str,
            return_type: str,
            modifiers: Iterable[str] = (),
            args: Optional[JavaVariable|Iterable[JavaVariable]] = None,
            body: Optional[str|Iterable[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            hash_arg: Optional[str] = None,
            hash_type: Optional[str] = None,
            is_override: Optional[bool] = None
    ):
        super().__init__(name, return_type, modifiers,
                             args, body, comment=comment, is_override=is_override)
        self.hash_arg = hash_arg
        self.hash_type = hash_type
        self.memo_class = mc = JavaClass(
            'Memo',
            modifiers=('private', 'static'),
            generics=['U']
        )
        mc.add( JavaField('item', 'U', ('final',)) )
        if cls:
            cls.add(self.memo_class)
            cls.imports.add(MAP)
            cls.imports.add(MAP_IMPL)

    def _get_hash_arg_code(self) -> str:
        if self.hash_arg and '=' in self.hash_arg:
            return f"{self.hash_type} {self.hash_arg};"
        else:
            return ''

    def _get_head_private(self) -> str:
        return f"{self.modifiers} {self.type} _{self.name}({self._get_args()})"

    @property
    def declaration(self) -> str:
        """
        Returns the full declaration of the function or method.
        """
        s = 'static ' if self.is_static else ''
        o = '@Override\n  ' if self.is_override and not self.is_constructor else ''
        if self.hash_type is None and self.args:
            hash_j_type = self.args[0].j_type
        else:
            hash_j_type = self.hash_type
        ret_type = JAVA_PRIMITIVES.get(self.type, self.type)
        return f"\n  private {s}final Map<{hash_j_type}, Memo<{ret_type}>> " \
               f"{self.name}_cache = new HashMap<>();\n" \
               f"  {o}{self._get_head()} {{\n{self.get_memoization_body()}\n  }}\n" \
               f"  {self._get_head_private()} {{\n{self._get_body()}\n  }}"

    def get_memoization_body(self) -> str:
        """
        This method is responsible for generating the code that goes into the memoization part.
        """
        args = ', '.join([a.name for a in self.args])
        if self.hash_arg:
            hash_arg = self.hash_arg
            if '=' in hash_arg:
                hash_arg = hash_arg[:hash_arg.index('=')].strip()
        elif self.args:
            hash_arg = self.args[0].name
        else:
            raise ValueError("missing argument for memoization")
        get_arg = self._get_hash_arg_code()
        if get_arg: get_arg += '\n    '
        ret_type = JAVA_PRIMITIVES.get(self.type, self.type)
        code = f"    {get_arg}Memo<{ret_type}> info = {self.name}_cache.get({hash_arg});\n" \
               f"    if (info != null) {{\n      return info.item;\n    }}\n" \
               f"    {self.type} result = _{self.name}({args});\n"
        # If the function returns a primitive type, we do not need to check whether the call was successful
        if ret_type != self.type:
            code += f"    {self.name}_cache.put({hash_arg}, new Memo<>(result));\n" \
                    f"    return result;"
        else:
            code += \
               f"    if (result != null) {{\n      {self.name}_cache.put({hash_arg}, new Memo<>(result));\n    }}\n" \
               f"    return result;"
        return code


class JavaMemoizedParserMethod(JavaMemoizedMethod):
    """
    This is a specialised version of the memoized method used for the parser, i.e. with a very specific
    memoization body.
    """

    def __init__(
            self,
            cls: 'JavaClass',
            name: str,
            return_type: str,
            args: Optional[JavaVariable|Iterable[JavaVariable]] = None,
            body: Optional[str|Iterable[str]|Callable] = None,
            *,
            comment: Optional[str] = None,
            is_non_empty_loop: Optional[bool] = False,
            is_static: Optional[bool] = False,
            is_public: Optional[bool] = True,
            is_override: Optional[bool] = None
    ):
        super().__init__(cls, name, return_type, args, body, comment=comment,
                         hash_arg='m = this.mark()', hash_type='int',
                         is_static=is_static, is_public=is_public, is_override=is_override)
        self.is_non_empty_loop = is_non_empty_loop
        self.memo_class.add( JavaVariable('end_mark', 'int', is_exposed=True, is_final=True) )
        self.memo_class.add( JavaMethod(self.memo_class, 'toString', 'String',
                                        body='if (item != null)\n      return item.toString() + ":~" + end_mark;\n'
                                             '    else\n      return "<null>:~" + end_mark;') )

    def get_memoization_body(self) -> str:
        """
        This method is responsible for generating the code that goes into the memoization part.
        """
        args = ', '.join([a.name for a in self.args])
        if self.hash_arg:
            hash_arg = self.hash_arg
            if '=' in hash_arg:
                hash_arg = hash_arg[:hash_arg.index('=')].strip()
        elif self.args:
            hash_arg = self.args[0].name
        else:
            raise ValueError("missing argument for memoization")
        get_arg = self._get_hash_arg_code()
        if get_arg: get_arg += '\n    '
        ret_type = JAVA_PRIMITIVES.get(self.type, self.type)
        code = f"    {get_arg}Memo<{ret_type}> info = {self.name}_cache.get({hash_arg});\n" \
               f"    if (info != null) {{\n" \
               f"      log(\"{self.name}() [cached]-> \" + info.toString());\n" \
               f"      this.reset(info.end_mark);\n" \
               f"      return info.item;\n" \
               f"    }}\n" \
               f"    logl(\"{self.name}() ...\");\n" \
               f"    this._level += 1;\n" \
               f"    {self.type} result = _{self.name}({args});\n" \
               f"    this._level -= 1;\n" \
               f"    log(\"{self.name}() [fresh]-> \", result);\n"
        # If the function returns a primitive type, we do not need to check whether the call was successful
        if ret_type != self.type:
            code += f"    {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                    f"    return result;"
        elif self.is_non_empty_loop:
            code += \
                f"    if (result.length > 0) {{\n" \
                f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
                f"      return result;" \
                f"    }}\n" \
                f"    return null;"
        else:
            code += \
               f"    if (result != null)\n" \
               f"      {self.name}_cache.put({hash_arg}, new Memo<>(result, this.mark()));\n" \
               f"    return result;"
        return code


def main():

    def print_declaration(obj: JavaClassOrInterface):
            print(obj.declaration)
            print('-' * 50)

    # Here is a simple class with some fields and methods
    jc = JavaClass('Test', ()).extends(JavaClass('Ancestor'))
    jc.add(JavaField('caption', 'String', ('public', 'final')))
    jc.add(JavaField('posX', 'int')) # .is_optional = True
    jc.add(JavaField('posY', 'int')) # .is_optional = True
    jc.add(jm:=JavaMethod('show', 'String', PUBLIC))
    jm.add('this.visible = true;')
    # TODO Make memoized methods work again after signature and type changes.
    jc.add(JavaMemoizedMethod(jc, 'eval', 'int', PUBLIC, [JavaVariable('code', 'String')],
                              body='return Integer.parse(code);',
                              hash_arg='code', hash_type='String'))
    print_declaration(jc)

    # The interface is generated automatically from the class above
    iface = JavaInterface('TestI')
    iface.add_all(jc)
    print_declaration(iface)

    # Enums are fully reimplemented, allowing us the flexibility to have custom base classes
    en = JavaPseudoEnum('BinOp')
    en.add(['Add', 'Sub', 'Mul', 'Div'])
    print_declaration(en)


if __name__ == '__main__':
    main()
